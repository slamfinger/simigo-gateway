// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "SimiGoReview",
    platforms: [.macOS(.v13)],
    products: [
        .library(name: "SimiGoReview", targets: ["SimiGoReview"]),
        .executable(name: "simigo-review", targets: ["SimiGoReviewCLI"]),
    ],
    targets: [
        .target(name: "SimiGoReview"),
        .executableTarget(name: "SimiGoReviewCLI", dependencies: ["SimiGoReview"]),
        .testTarget(name: "SimiGoReviewTests", dependencies: ["SimiGoReview"]),
    ]
)
