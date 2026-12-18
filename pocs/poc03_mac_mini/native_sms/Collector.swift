import Foundation
import SQLite3

// This read-only process has no network or production DB access. Only exact
// configured SMS sender IDs and business marker strings reach its private spool.
struct Config: Decodable {
    let database: String
    let output: String
    let floorAppleNS: Int64
    let senders: [String: [String]]
}
struct Notice: Codable {
    let rowid: Int64
    let guid: String
    let sender: String
    let appleNS: Int64
    let body: String
}
enum Failure: Error { case config, source, query, decode, output }
func string(_ stmt: OpaquePointer, _ i: Int32) -> String? {
    guard let p = sqlite3_column_text(stmt, i) else { return nil }
    return String(cString: p)
}
func decode(_ stmt: OpaquePointer, _ i: Int32) -> String? {
    guard let p = sqlite3_column_blob(stmt, i) else { return nil }
    let bytes = Data(bytes: p, count: Int(sqlite3_column_bytes(stmt, i)))
    // Apple typedstream NSString uses a length-prefixed UTF-8 payload.
    guard let marker = bytes.range(of: Data([1, 43])), marker.upperBound < bytes.count else { return nil }
    var j = marker.upperBound
    var count = Int(bytes[j]); j += 1
    if count == 0x81 || count == 0x82 {
        let n = count == 0x81 ? 2 : 4
        guard j + n <= bytes.count else { return nil }
        count = 0
        for k in 0..<n { count |= Int(bytes[j+k]) << (8*k) }
        j += n
    } else if count >= 128 { return nil }
    guard count > 0, count <= 8192, j + count <= bytes.count else { return nil }
    return String(data: bytes[j..<j+count], encoding: .utf8)
}
func ownerOnly(_ url: URL, mode: Int) throws {
    let values = try FileManager.default.attributesOfItem(atPath: url.path)
    guard (values[.ownerAccountID] as? NSNumber)?.intValue == Int(getuid()),
          (values[.posixPermissions] as? NSNumber)?.intValue == mode,
          values[.type] as? FileAttributeType != .typeSymbolicLink else { throw Failure.config }
}
func run() throws {
    guard CommandLine.arguments.count <= 2 else { throw Failure.config }
    let configURL = CommandLine.arguments.count == 2
        ? URL(fileURLWithPath: CommandLine.arguments[1])
        : FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(
            "Library/Application Support/WealthPilotSMSResearch/production-config.json")
    try ownerOnly(configURL, mode: 0o600)
    let config = try JSONDecoder().decode(Config.self, from: Data(contentsOf: configURL))
    guard config.database.hasPrefix("/"), config.output.hasPrefix("/"), !config.senders.isEmpty,
          config.senders.count <= 40, config.floorAppleNS > 0 else { throw Failure.config }
    #if !DEBUG
    let expected = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Messages/chat.db").standardizedFileURL.path
    guard URL(fileURLWithPath: config.database).standardizedFileURL.path == expected else { throw Failure.config }
    #endif
    let folder = URL(fileURLWithPath: config.output, isDirectory: true)
    try ownerOnly(folder, mode: 0o700)
    var db: OpaquePointer?
    guard sqlite3_open_v2(config.database, &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_NOMUTEX, nil) == SQLITE_OK,
          let db else { throw Failure.source }
    defer { sqlite3_close(db) }
    sqlite3_busy_timeout(db, 3000)
    guard sqlite3_exec(db, "PRAGMA query_only=ON", nil, nil, nil) == SQLITE_OK else { throw Failure.source }
    // Re-evaluate the bounded approved window on every poll; GUID/row ID and
    // the consumer's durable receipts permit retry after any interrupted write.
    let placeholders = config.senders.keys.map { _ in "?" }.joined(separator: ",")
    let sql = "SELECT m.ROWID,m.guid,h.id,m.date,m.text,m.attributedBody FROM message m JOIN handle h ON h.ROWID=m.handle_id WHERE m.is_from_me=0 AND m.date>=? AND h.id IN (" + placeholders + ") ORDER BY m.ROWID"
    var statement: OpaquePointer?
    guard sqlite3_prepare_v2(db, sql, -1, &statement, nil) == SQLITE_OK, let statement else { throw Failure.query }
    defer { sqlite3_finalize(statement) }
    sqlite3_bind_int64(statement, 1, config.floorAppleNS)
    for (index, sender) in config.senders.keys.sorted().enumerated() {
        let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
        sqlite3_bind_text(statement, Int32(index+2), sender, -1, transient)
    }
    var records = [Notice]()
    var rc = sqlite3_step(statement)
    while rc == SQLITE_ROW {
        guard let guid = string(statement, 1), let sender = string(statement, 2),
              let markers = config.senders[sender] else { throw Failure.query }
        guard let body = string(statement, 4) ?? decode(statement, 5) else { throw Failure.decode }
        if !body.contains("验证码") && !body.contains("动态密码") && !body.contains("校验码")
           && !body.contains("短信密码") && !body.contains("一次性密码"),
           body.utf8.count <= 8192, markers.contains(where: { !$0.isEmpty && body.contains($0) }) {
            records.append(Notice(rowid: sqlite3_column_int64(statement, 0), guid: guid,
                                  sender: sender, appleNS: sqlite3_column_int64(statement, 3), body: body))
            guard records.count <= 10000 else { throw Failure.output }
        }
        rc = sqlite3_step(statement)
    }
    guard rc == SQLITE_DONE else { throw Failure.query }
    // umask protects the temporary file created by atomic replacement.
    let data = try JSONEncoder().encode(records)
    try data.write(to: folder.appendingPathComponent("notices.json"), options: .atomic)
    try ownerOnly(folder.appendingPathComponent("notices.json"), mode: 0o600)
}
umask(0o077)
do { try run(); print("NATIVE_SMS_EXPORT_OK") }
catch { fputs("NATIVE_SMS_EXPORT_FAILED\n", stderr); exit(1) }
