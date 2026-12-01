import XCTest
import SimiGoReview

let patch = """
diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,3 +1,4 @@
 import os
+import subprocess
 value = os.environ["TOKEN"]
 print(value)
"""

func chatReply(_ content: String, finish: String = "stop") -> Data {
    let payload: [String: Any] = [
        "choices": [["finish_reason": finish, "message": ["content": content]]],
    ]
    return try! JSONSerialization.data(withJSONObject: payload)
}

final class FakeTransport: Transport {
    private var replies: [Result<Data, Error>]
    private(set) var requests: [URLRequest] = []

    init(_ replies: [Result<Data, Error>]) {
        self.replies = replies
    }

    init(_ raw: [Data]) {
        self.replies = raw.map { .success($0) }
    }

    func send(_ request: URLRequest) throws -> Data {
        requests.append(request)
        return try replies.removeFirst().get()
    }
}

func fakeClient(_ replies: [Data]) throws -> SimiGoClient {
    SimiGoClient(origin: try LoopbackOrigin("http://127.0.0.1:8000"),
                 transport: FakeTransport(replies))
}

final class LoopbackTests: XCTestCase {
    func testAcceptsALoopbackOrigin() throws {
        let origin = try LoopbackOrigin("http://127.0.0.1:8000")
        XCTAssertEqual("127.0.0.1", origin.host)
        XCTAssertEqual(8000, origin.port)
        XCTAssertEqual("http://127.0.0.1:8000", origin.base)
        XCTAssertEqual("http://[::1]:8000", try LoopbackOrigin("http://[::1]:8000").base)
    }

    func testRejectsAnythingElse() {
        for value in ["https://127.0.0.1:8000",
                      "http://localhost:8000",
                      "http://10.0.0.2:8000",
                      "http://127.0.0.1:8000/v1",
                      "http://user:pw@127.0.0.1:8000",
                      "http://127.0.0.1:8000/?q=1"] {
            XCTAssertThrowsError(try LoopbackOrigin(value), value)
        }
    }
}

final class SplitTests: XCTestCase {
    func testGroupsByFileAndRespectsTheCap() {
        let second = patch.replacingOccurrences(of: "app.py", with: "other.py")
        let one = splitPatch(patch + "\n" + second, maxChars: 10_000)
        XCTAssertEqual(1, one.count)
        XCTAssertTrue(one[0].label.contains("app.py"))
        XCTAssertTrue(one[0].label.contains("other.py"))

        let two = splitPatch(patch + "\n" + second, maxChars: patch.count + 10)
        XCTAssertEqual(2, two.count)
        XCTAssertEqual("app.py", two[0].label)
    }

    func testAnOversizedFileIsTruncatedRatherThanDropped() {
        let chunks = splitPatch(patch, maxChars: 40)
        XCTAssertEqual(1, chunks.count)
        XCTAssertLessThanOrEqual(chunks[0].text.count, 40)
    }
}

final class ExtractTests: XCTestCase {
    func testPlainJSON() throws {
        XCTAssertEqual(0, (try extractJSON("{\"findings\": []}")["findings"] as? [Any])?.count)
    }

    func testFencedJSONWithLeadingProse() throws {
        let reply = "Here you go:\n```json\n{\"findings\": [{\"severity\": \"nit\"}]}\n```\n"
        XCTAssertEqual(1, (try extractJSON(reply)["findings"] as? [Any])?.count)
    }

    func testNoJSONAtAll() {
        XCTAssertThrowsError(try extractJSON("I could not review this."))
    }
}

final class AcceptTests: XCTestCase {
    func testRejectsAFabricatedQuote() {
        let raw: [String: Any] = ["severity": "blocker", "claim": "x", "quote": "+does_not_exist_anywhere"]
        let (finding, rejection) = accept(raw, corpus: normalize(patch))
        XCTAssertNil(finding)
        XCTAssertEqual("quote does not appear in the patch", rejection?["reason"] as? String)
    }

    func testRejectsAShortQuote() {
        let raw: [String: Any] = ["severity": "major", "claim": "x", "quote": "+import"]
        XCTAssertNil(accept(raw, corpus: normalize(patch)).0)
    }

    func testRejectsASeverityOutsideTheSet() {
        let raw: [String: Any] = ["severity": "catastrophe", "claim": "x", "quote": "+import subprocess"]
        XCTAssertNil(accept(raw, corpus: normalize(patch)).0)
    }

    func testAcceptsAQuoteThatIsReallyThere() {
        let raw: [String: Any] = ["severity": "major", "claim": "unused", "quote": "+import subprocess"]
        XCTAssertEqual("unused", accept(raw, corpus: normalize(patch)).0?.claim)
    }
}

final class VerdictTests: XCTestCase {
    func finding(_ severity: String) -> Finding {
        Finding(severity: severity, claim: "x", quote: "+q", file: "", fix: "", verified: false)
    }

    func testMapping() {
        XCTAssertEqual("pass", verdict(for: [finding("nit")]))
        XCTAssertEqual("revise", verdict(for: [finding("minor"), finding("major")]))
        XCTAssertEqual("block", verdict(for: [finding("major"), finding("blocker")]))
    }
}

final class ReviewFlowTests: XCTestCase {
    func testKeepsVerifiedFindingsAndReportsTheRest() throws {
        let reply = """
        {"findings": [
          {"severity": "major", "claim": "unused import", "quote": "+import subprocess", "fix": "drop it"},
          {"severity": "blocker", "claim": "hallucinated", "quote": "+does_not_exist_anywhere"}
        ]}
        """
        let client = try fakeClient([chatReply(reply),
                                     chatReply("{\"refuted\": false, \"reason\": \"never called\"}")])
        let report = try reviewPatch(chunks: [Chunk(label: "app.py", text: patch)],
                                     client: client, model: "m")
        XCTAssertEqual("revise", report.verdict)
        XCTAssertEqual(["unused import"], report.findings.map { $0.claim })
        XCTAssertEqual(1, report.dropped.count)
        XCTAssertTrue(report.findings[0].verified)
        XCTAssertTrue(report.refutationUsed)
        XCTAssertEqual(1, report.chunks)
    }

    func testARefutedFindingIsDroppedAndTheVerdictClears() throws {
        let reply = """
        {"findings": [{"severity": "blocker", "claim": "the lock cannot work", "quote": "+import subprocess"}]}
        """
        let client = try fakeClient([chatReply(reply),
                                     chatReply("{\"refuted\": true, \"reason\": \"needs a second writer\"}")])
        let report = try reviewPatch(chunks: [Chunk(label: "app.py", text: patch)],
                                     client: client, model: "m")
        XCTAssertEqual("pass", report.verdict)
        XCTAssertTrue(report.findings.isEmpty)
        XCTAssertEqual("refuted by the second pass", report.dropped[0]["reason"] as? String)
    }

    func testAFailedRefutationKeepsTheFindingButNeverVerifiesIt() throws {
        let reply = """
        {"findings": [{"severity": "major", "claim": "x", "quote": "+import subprocess"}]}
        """
        let client = try fakeClient([chatReply(reply), chatReply("not json at all")])
        let report = try reviewPatch(chunks: [Chunk(label: "app.py", text: patch)],
                                     client: client, model: "m")
        XCTAssertEqual("revise", report.verdict)
        XCTAssertEqual(1, report.findings.count)
        XCTAssertFalse(report.findings[0].verified)
    }

    func testRefutationCanBeSwitchedOff() throws {
        let reply = """
        {"findings": [{"severity": "major", "claim": "x", "quote": "+import subprocess"}]}
        """
        let transport = FakeTransport([chatReply(reply)])
        let client = SimiGoClient(origin: try LoopbackOrigin("http://127.0.0.1:8000"),
                                  transport: transport)
        let report = try reviewPatch(chunks: [Chunk(label: "app.py", text: patch)],
                                     client: client, model: "m", refute: false)
        XCTAssertEqual(1, transport.requests.count)
        XCTAssertFalse(report.refutationUsed)
        XCTAssertFalse(report.findings[0].verified)
    }

    func testFileContextIsPassedOnlyWhenPresent() throws {
        let transport = FakeTransport([chatReply("{\"findings\": []}"),
                                       chatReply("{\"findings\": []}")])
        let client = SimiGoClient(origin: try LoopbackOrigin("http://127.0.0.1:8000"),
                                  transport: transport)
        _ = try reviewPatch(chunks: [Chunk(label: "app.py", text: patch)],
                            client: client, model: "m")
        _ = try reviewPatch(chunks: [Chunk(label: "app.py", text: patch)], client: client,
                            model: "m", files: "### app.py\n```\nprint('full body')\n```")
        let bodies = transport.requests.map { request -> String in
            let data = request.httpBody ?? Data()
            return String(decoding: data, as: UTF8.self)
        }
        XCTAssertFalse(bodies[0].contains("full body"))
        XCTAssertTrue(bodies[1].contains("full body"))
    }
}

final class FileContextTests: XCTestCase {
    func testReadsTheFilesThePatchTouches() throws {
        XCTAssertEqual(["app.py"], touchedFiles(patch))
        let root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("simigo-review-context-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        try "import os\nprint('body')\n".write(to: root.appendingPathComponent("app.py"),
                                              atomically: true, encoding: .utf8)
        let context = readFileContext(repository: root, patch: patch)
        XCTAssertTrue(context.contains("### app.py"))
        XCTAssertTrue(context.contains("print('body')"))
    }

    func testAMissingFileIsSkippedNotFatal() throws {
        let root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("simigo-review-missing-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        XCTAssertEqual("", readFileContext(repository: root, patch: patch))

        let escape = patch.replacingOccurrences(of: "a/app.py", with: "a/../../etc/hosts")
        XCTAssertEqual("", readFileContext(repository: root, patch: escape))
    }
}

final class CollectPatchTests: XCTestCase {
    func testReadsARealRepositoryWithoutTouchingIt() throws {
        let root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("simigo-review-git-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let path = root.path
        try runGit(path, ["init", "-q"])
        try runGit(path, ["config", "user.email", "test@example.com"])
        try runGit(path, ["config", "user.name", "Test"])
        try "one\n".write(to: root.appendingPathComponent("a.txt"), atomically: true, encoding: .utf8)
        try runGit(path, ["add", "a.txt"])
        try runGit(path, ["commit", "-qm", "base"])
        try "one\ntwo\n".write(to: root.appendingPathComponent("a.txt"), atomically: true, encoding: .utf8)

        let diff = try collectPatch(repository: path, base: "HEAD")
        XCTAssertTrue(diff.contains("+two"))
        XCTAssertEqual("one\ntwo\n", try String(contentsOf: root.appendingPathComponent("a.txt"), encoding: .utf8))
    }
}

final class ClientTests: XCTestCase {
    func testChatRejectsATruncatedReply() throws {
        let client = try fakeClient([chatReply("partial", finish: "length")])
        XCTAssertThrowsError(try client.chat(model: "m", messages: [], maxTokens: 8))
    }

    func testChatRejectsAnEmptyReply() throws {
        let client = try fakeClient([chatReply("   ")])
        XCTAssertThrowsError(try client.chat(model: "m", messages: [], maxTokens: 8))
    }

    func testLocalModelComesFromHealth() throws {
        let body = try JSONSerialization.data(withJSONObject: ["status": "ok", "model": "some-model"])
        let client = try fakeClient([body])
        XCTAssertEqual("some-model", try client.localModel())
    }
}
