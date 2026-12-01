import Darwin
import Foundation
import SimiGoReview

struct Options {
    var repo = "."
    var base = "origin/main"
    var staged = false
    var paths: [String] = []
    var patch: String?
    var baseURL = "http://127.0.0.1:8000"
    var model: String?
    var timeout: Double = 600
    var maxDiffChars = 24000
    var maxTokens = 1200
    var withFiles = false
    var refute = true
    var out: String?
    var format = "text"
}

struct UsageError: Error, CustomStringConvertible {
    let description: String
}

let usage = """
simigo-review: review a real patch with the model behind SimiGo, locally.

  simigo-review                              review the work tree against origin/main
  simigo-review --patch p.diff --with-files
  simigo-review --base HEAD~1 --format json --out review.json

  --repo PATH          repository to read the patch from (default .)
  --base REF           git ref to diff against (default origin/main)
  --staged             review the index instead of the work tree
  --path PATH          limit the diff to this path; repeatable
  --patch FILE         review this patch file instead of running git
  --base-url URL       SimiGo loopback origin (default http://127.0.0.1:8000)
  --model ID           model id; default is whatever SimiGo /health reports
  --timeout SECONDS    request timeout (default 600)
  --max-diff-chars N   chunk budget in characters (default 24000)
  --max-tokens N       reply budget per model call (default 1200)
  --with-files         also send the current content of every touched file
  --no-refute          skip the second pass that tries to refute each finding
  --out FILE           write the JSON report here
  --format text|json   stdout format (default text)

Exit: 0 pass, 1 findings, 2 could not review.
"""

func parse(_ arguments: [String]) throws -> Options {
    var options = Options()
    var index = 0
    func value(_ flag: String) throws -> String {
        index += 1
        guard index < arguments.count else { throw UsageError(description: "\(flag) needs a value") }
        return arguments[index]
    }
    while index < arguments.count {
        let flag = arguments[index]
        switch flag {
        case "--repo": options.repo = try value(flag)
        case "--base": options.base = try value(flag)
        case "--staged": options.staged = true
        case "--path": options.paths.append(try value(flag))
        case "--patch": options.patch = try value(flag)
        case "--base-url": options.baseURL = try value(flag)
        case "--model": options.model = try value(flag)
        case "--timeout": options.timeout = try number(try value(flag), flag)
        case "--max-diff-chars": options.maxDiffChars = try integer(try value(flag), flag)
        case "--max-tokens": options.maxTokens = try integer(try value(flag), flag)
        case "--with-files": options.withFiles = true
        case "--no-refute": options.refute = false
        case "--out": options.out = try value(flag)
        case "--format":
            let format = try value(flag)
            guard format == "text" || format == "json" else {
                throw UsageError(description: "--format must be text or json")
            }
            options.format = format
        case "--help", "-h":
            print(usage)
            exit(0)
        default:
            throw UsageError(description: "unknown option \(flag)\n\n\(usage)")
        }
        index += 1
    }
    return options
}

func number(_ text: String, _ flag: String) throws -> Double {
    guard let value = Double(text) else { throw UsageError(description: "\(flag) needs a number") }
    return value
}

func integer(_ text: String, _ flag: String) throws -> Int {
    guard let value = Int(text), value > 0 else {
        throw UsageError(description: "\(flag) needs a positive integer")
    }
    return value
}

func readPatch(_ options: Options) throws -> String {
    if let path = options.patch {
        let expanded = (path as NSString).expandingTildeInPath
        guard let data = FileManager.default.contents(atPath: expanded) else {
            throw UsageError(description: "cannot read patch \(expanded)")
        }
        return String(decoding: data, as: UTF8.self)
    }
    return try collectPatch(repository: options.repo, base: options.base,
                            stagedOnly: options.staged, paths: options.paths)
}

func printText(_ report: ReviewReport) {
    print("verdict: \(report.verdict)   model: \(report.model)   chunks: \(report.chunks)")
    if report.contextUsed { print("information space: used") }
    if report.findings.isEmpty {
        print("no finding survived verification")
    }
    for item in report.findings {
        let where_ = item.file.isEmpty ? "" : " [\(item.file)]"
        let doubt = (item.verified || !report.refutationUsed) ? "" : "  (refutation pass failed)"
        print("- \(item.severity)\(where_): \(item.claim)\(doubt)")
        print("    quote: \(String(item.quote.prefix(180)))")
        if !item.fix.isEmpty { print("    fix:   \(String(item.fix.prefix(220)))") }
    }
    if !report.dropped.isEmpty {
        print("dropped \(report.dropped.count) unverifiable finding(s):")
        for item in report.dropped {
            let reason = item["reason"] as? String ?? "?"
            let detail = item["detail"] as? String ?? ""
            print("  - \(reason): \(String(detail.prefix(160)))")
        }
    }
}

func jsonData(_ report: ReviewReport) throws -> Data {
    try JSONSerialization.data(withJSONObject: report.toDictionary(),
                               options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
}

func run(_ options: Options) throws -> Int32 {
    let patchText = try readPatch(options)
    let chunks = splitPatch(patchText, maxChars: options.maxDiffChars)
    guard !chunks.isEmpty else {
        FileHandle.standardError.write(Data("nothing to review: the patch is empty\n".utf8))
        return 2
    }
    let client = try SimiGoClient(baseURL: options.baseURL, timeout: options.timeout)
    let model = try options.model ?? client.localModel()
    let files = options.withFiles
        ? readFileContext(repository: URL(fileURLWithPath: (options.repo as NSString).expandingTildeInPath),
                          patch: patchText)
        : ""
    let report = try reviewPatch(chunks: chunks, client: client, model: model,
                                 files: files, maxTokens: options.maxTokens, refute: options.refute)
    let data = try jsonData(report)
    if let out = options.out {
        try data.write(to: URL(fileURLWithPath: (out as NSString).expandingTildeInPath))
    }
    if options.format == "json" {
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data("\n".utf8))
    } else {
        printText(report)
    }
    return report.verdict == "pass" ? 0 : 1
}

do {
    let options = try parse(Array(CommandLine.arguments.dropFirst()))
    exit(try run(options))
} catch {
    FileHandle.standardError.write(Data("simigo-review: \(error)\n".utf8))
    exit(2)
}
