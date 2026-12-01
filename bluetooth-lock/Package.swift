// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "BTLock",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "BTLock", targets: ["BTLock"])
    ],
    targets: [
        .executableTarget(
            name: "BTLock",
            path: "Sources/BTLock"
        )
    ]
)
