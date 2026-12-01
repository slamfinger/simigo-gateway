import Foundation
import Network

public enum SimiGoError: Error, CustomStringConvertible {
    case badBaseURL(String)
    case transport(String)
    case http(Int, String)
    case invalidReply(String)

    public var description: String {
        switch self {
        case .badBaseURL(let detail):
            return "base URL: \(detail)"
        case .transport(let detail):
            return "transport failed: \(detail)"
        case .http(let status, let body):
            return "SimiGo returned HTTP \(status): \(body)"
        case .invalidReply(let detail):
            return "SimiGo reply: \(detail)"
        }
    }
}

/// An http origin whose host is a literal loopback address.
public struct LoopbackOrigin: Equatable {
    public let host: String
    public let port: Int

    public init(_ value: String) throws {
        guard let components = URLComponents(string: value) else {
            throw SimiGoError.badBaseURL("not a URL: \(value)")
        }
        guard components.scheme == "http" else {
            throw SimiGoError.badBaseURL("must be http, not \(components.scheme ?? "nothing")")
        }
        guard components.user == nil, components.password == nil else {
            throw SimiGoError.badBaseURL("must not carry credentials")
        }
        guard components.path.isEmpty || components.path == "/" else {
            throw SimiGoError.badBaseURL("must not carry a path")
        }
        guard components.query == nil, components.fragment == nil else {
            throw SimiGoError.badBaseURL("must not carry a query or fragment")
        }
        guard let host = components.host else {
            throw SimiGoError.badBaseURL("has no host")
        }
        // A literal address only: IPv4Address("localhost") is nil, which is the point.
        let literal = host.hasPrefix("[") && host.hasSuffix("]")
            ? String(host.dropFirst().dropLast())
            : host
        let isLoopback = IPv4Address(literal)?.isLoopback ?? IPv6Address(literal)?.isLoopback ?? false
        guard isLoopback else {
            throw SimiGoError.badBaseURL("must use a literal loopback IP address, not \(host)")
        }
        self.host = literal
        self.port = components.port ?? 80
    }

    public var base: String {
        host.contains(":") ? "http://[\(host)]:\(port)" : "http://\(host):\(port)"
    }
}

public protocol Transport {
    func send(_ request: URLRequest) throws -> Data
}

public final class URLSessionTransport: Transport {
    private let session: URLSession
    private let limit: Int

    public init(timeout: TimeInterval, limit: Int = 4 * 1024 * 1024) {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = timeout
        configuration.timeoutIntervalForResource = timeout
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        self.session = URLSession(configuration: configuration)
        self.limit = limit
    }

    private final class Outcome {
        var value: Result<Data, Error> = .failure(SimiGoError.transport("no response"))
    }

    public func send(_ request: URLRequest) throws -> Data {
        let semaphore = DispatchSemaphore(value: 0)
        let outcome = Outcome()
        session.dataTask(with: request) { data, response, error in
            defer { semaphore.signal() }
            if let error {
                outcome.value = .failure(SimiGoError.transport(error.localizedDescription))
                return
            }
            guard let http = response as? HTTPURLResponse else {
                outcome.value = .failure(SimiGoError.transport("no HTTP response"))
                return
            }
            let body = data ?? Data()
            guard http.statusCode < 400 else {
                let detail = String(decoding: body.prefix(400), as: UTF8.self)
                outcome.value = .failure(SimiGoError.http(http.statusCode, detail))
                return
            }
            outcome.value = .success(body)
        }.resume()
        semaphore.wait()
        return try outcome.value.get()
    }
}

/// Two calls only: the local model, and optionally /health to learn its id.
public struct SimiGoClient {
    public let origin: LoopbackOrigin
    private let transport: Transport

    public init(baseURL: String = "http://127.0.0.1:8000", timeout: TimeInterval = 600) throws {
        self.origin = try LoopbackOrigin(baseURL)
        self.transport = URLSessionTransport(timeout: timeout)
    }

    public init(origin: LoopbackOrigin, transport: Transport) {
        self.origin = origin
        self.transport = transport
    }

    private func request(_ method: String, _ path: String, payload: [String: Any]? = nil) throws -> [String: Any] {
        guard let url = URL(string: origin.base + path) else {
            throw SimiGoError.badBaseURL("cannot build \(path)")
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("close", forHTTPHeaderField: "Connection")
        if let payload {
            request.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: payload)
        }
        let data = try transport.send(request)
        guard let decoded = try? JSONSerialization.jsonObject(with: data) else {
            throw SimiGoError.invalidReply("not JSON")
        }
        guard let object = decoded as? [String: Any] else {
            throw SimiGoError.invalidReply("must be a JSON object")
        }
        return object
    }

    public func localModel() throws -> String {
        let health = try request("GET", "/health")
        guard let model = health["model"] as? String, !model.isEmpty else {
            throw SimiGoError.invalidReply("/health did not report a model")
        }
        return model
    }

    public func chat(model: String, messages: [[String: String]],
                     maxTokens: Int, temperature: Double = 0) throws -> String {
        let reply = try request("POST", "/v1/chat/completions", payload: [
            "model": model,
            "messages": messages,
            "max_tokens": maxTokens,
            "temperature": temperature,
            "stream": false,
        ])
        guard let choices = reply["choices"] as? [[String: Any]], let choice = choices.first else {
            throw SimiGoError.invalidReply("carried no choice")
        }
        if choice["finish_reason"] as? String == "length" {
            throw SimiGoError.invalidReply(
                "the model hit the token cap before finishing; raise --max-tokens or review fewer files at a time")
        }
        guard let message = choice["message"] as? [String: Any],
              let content = message["content"] as? String,
              !content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw SimiGoError.invalidReply("carried no text")
        }
        return content
    }
}
