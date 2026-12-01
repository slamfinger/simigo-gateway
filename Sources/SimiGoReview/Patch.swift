import Foundation

public struct Chunk: Equatable {
    public let label: String
    public let text: String

    public init(label: String, text: String) {
        self.label = label
        self.text = text
    }
}

public enum DiffError: Error, CustomStringConvertible {
    case git(String)
    case notARepository(String)

    public var description: String {
        switch self {
        case .git(let detail): return "git: \(detail)"
        case .notARepository(let path): return "not a git repository: \(path)"
        }
    }
}

@discardableResult
public func runGit(_ repository: String, _ arguments: [String]) throws -> String {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
    process.arguments = ["git", "-C", repository] + arguments
    let output = Pipe()
    let errors = Pipe()
    process.standardOutput = output
    process.standardError = errors
    try process.run()
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    guard process.terminationStatus == 0 else {
        let detail = String(decoding: errors.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        throw DiffError.git("git \(arguments.joined(separator: " ")) failed: \(detail.prefix(400))")
    }
    return String(decoding: data, as: UTF8.self)
}

/// Diff the working tree (or one commit range) without touching the index.
public func collectPatch(repository: String, base: String,
                         stagedOnly: Bool = false, paths: [String] = []) throws -> String {
    var arguments = ["diff", "--no-color", "--no-ext-diff", "-U3"]
    if stagedOnly { arguments.append("--cached") }
    if !base.isEmpty { arguments.append(base) }
    arguments.append("--")
    arguments.append(contentsOf: paths)
    let text = try runGit(repository, arguments)
    if !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { return text }
    // An empty working-tree diff usually means the caller meant a commit range.
    if !base.isEmpty && !stagedOnly {
        var range = ["diff", "--no-color", "--no-ext-diff", "-U3", "\(base)...HEAD", "--"]
        range.append(contentsOf: paths)
        return try runGit(repository, range)
    }
    return ""
}

/// Group file sections into chunks that each fit the character budget.
public func splitPatch(_ patch: String, maxChars: Int) -> [Chunk] {
    guard !patch.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return [] }
    var files: [Chunk] = []
    var current: [String] = []
    var label = "patch"
    for line in patch.split(separator: "\n", omittingEmptySubsequences: false) {
        let text = String(line)
        if text.hasPrefix("diff --git ") {
            if !current.isEmpty {
                files.append(Chunk(label: label, text: current.joined(separator: "\n")))
            }
            current = [text]
            let name = text.components(separatedBy: " b/").last ?? ""
            label = name.trimmingCharacters(in: .whitespaces).isEmpty ? "patch" : name.trimmingCharacters(in: .whitespaces)
        } else if !current.isEmpty {
            current.append(text)
        } else {
            current = [text]
        }
    }
    if !current.isEmpty {
        files.append(Chunk(label: label, text: current.joined(separator: "\n")))
    }

    var chunks: [Chunk] = []
    var buffer = ""
    var names: [String] = []
    for file in files {
        if file.text.count > maxChars {
            if !buffer.isEmpty {
                chunks.append(Chunk(label: names.joined(separator: ", "), text: buffer))
                buffer = ""
                names = []
            }
            chunks.append(Chunk(label: file.label, text: String(file.text.prefix(maxChars))))
            continue
        }
        if !buffer.isEmpty && buffer.count + file.text.count > maxChars {
            chunks.append(Chunk(label: names.joined(separator: ", "), text: buffer))
            buffer = ""
            names = []
        }
        buffer += file.text
        names.append(file.label)
    }
    if !buffer.isEmpty {
        chunks.append(Chunk(label: names.joined(separator: ", "), text: buffer))
    }
    return chunks
}

public func touchedFiles(_ patch: String) -> [String] {
    var names = Set<String>()
    for line in patch.split(separator: "\n", omittingEmptySubsequences: false)
    where line.hasPrefix("+++ b/") {
        names.insert(String(line.dropFirst("+++ b/".count)))
    }
    return names.sorted()
}

/// The current content of the files the patch touches.
///
/// A bare hunk hides the code below it, and a reviewer that cannot see that code
/// reports the behaviour it cannot see as missing. Unreadable or escaping paths are
/// skipped: missing context must not fail the review.
public func readFileContext(repository: URL, patch: String, perFileChars: Int = 20000) -> String {
    var blocks: [String] = []
    for name in touchedFiles(patch) {
        if name.hasPrefix("/") || name.split(separator: "/").contains("..") { continue }
        let url = repository.appendingPathComponent(name)
        guard let data = try? Data(contentsOf: url) else { continue }
        var text = String(decoding: data, as: UTF8.self)
        if text.count > perFileChars {
            text = String(text.prefix(perFileChars)) + "\n[truncated at \(perFileChars) chars]"
        }
        blocks.append("### \(name)\n```\n\(text)\n```")
    }
    return blocks.joined(separator: "\n\n")
}
