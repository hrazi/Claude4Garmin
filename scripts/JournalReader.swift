import Darwin
import Foundation

// launchd supplies one connected Unix socket as stdin/stdout for each request.
enum ReaderError: Error { case invalidRequest, unavailable }

struct Entry: Codable {
    let id: Int
    let uuid: String
    let date: String
    let draft: Bool
    let bookmarked: Bool?
    let title: String?
    var text: String?
    var hasText: Bool?
}

func readJournal(_ request: [String]) throws -> Data {
    let arguments: [String]
    if request == ["list"] {
        arguments = ["list", "--json"]
    } else if request.count == 2, request[0] == "show",
              let id = Int(request[1]), id > 0 {
        arguments = ["show", String(id), "--json"]
    } else {
        throw ReaderError.invalidRequest
    }

    let process = Process()
    process.executableURL = Bundle.main.bundleURL
        .appendingPathComponent("Contents/Helpers/journal-cli")
    process.arguments = arguments
    process.standardInput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice
    let pipe = Pipe()
    process.standardOutput = pipe
    try process.run()
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    guard process.terminationStatus == 0 else { throw ReaderError.unavailable }

    let decoder = JSONDecoder()
    let encoder = JSONEncoder()
    if arguments[0] == "list" {
        var entries = try decoder.decode([Entry].self, from: data).filter { !$0.draft }
        for index in entries.indices {
            entries[index].hasText = !(entries[index].text ?? "").isEmpty
            entries[index].text = nil
        }
        return try encoder.encode(entries)
    }
    let entry = try decoder.decode(Entry.self, from: data)
    guard !entry.draft, String(entry.id) == arguments[1] else {
        throw ReaderError.unavailable
    }
    return try encoder.encode(entry)
}

alarm(20)
do {
    let data = FileHandle.standardInput.readData(ofLength: 256)
    let request = try JSONDecoder().decode([String].self, from: data)
    FileHandle.standardOutput.write(try readJournal(request))
} catch {
    FileHandle.standardOutput.write(Data(#"{"error":"unavailable"}"#.utf8))
}
