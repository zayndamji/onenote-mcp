// onenote-copier: copies OneNote for Mac's full-text search index databases and
// its page cache out of OneNote's app container into a folder this project owns,
// so nothing else (Claude, the MCP server, a terminal) needs Full Disk Access.
// It copies only what changed, and removes copies of files OneNote deleted.
//
// Only this binary gets Full Disk Access. It re-launches itself with
// macOS "responsibility" disclaimed, so macOS checks this binary's own
// permission instead of the terminal's that started it.
//
// The source and destination are fixed in the code. The only options are
// --once, --max-per-minute N and --verbose.

import Darwin
import Foundation
import SQLite3

// MARK: - Fixed paths

func realHome() -> String {
    // From the user database, not $HOME, so the environment can't redirect paths.
    guard let pw = getpwuid(getuid()), let dir = pw.pointee.pw_dir else {
        fputs("error: can't find the home folder\n", stderr)
        exit(1)
    }
    return String(cString: dir)
}

#if COPIER_TEST
// Test builds only (copier/test.py). Never grant Full Disk Access to a test build.
let sourceRoot = ProcessInfo.processInfo.environment["COPIER_TEST_SOURCE"]!
let destRoot = ProcessInfo.processInfo.environment["COPIER_TEST_DEST"]!
#else
let sourceRoot = realHome()
    + "/Library/Containers/com.microsoft.onenote.mac/Data/Library/Application Support/Microsoft User Data/OneNote"
let destRoot = realHome() + "/Library/Application Support/OneNote MCP/snapshot"
#endif

let childMarker = "ONENOTE_COPIER_DISCLAIMED"

// MARK: - Options

struct Options {
    var once = false
    var maxPerMinute = 12  // every 5 s
    var verbose = false
}

func parseOptions() -> Options {
    var opts = Options()
    var args = CommandLine.arguments.dropFirst()
    while let arg = args.popFirst() {
        switch arg {
        case "--once":
            opts.once = true
        case "-v", "--verbose":
            opts.verbose = true
        case "--max-per-minute":
            guard let value = args.popFirst(), let n = Int(value), (1...60).contains(n) else {
                fputs("error: --max-per-minute takes a whole number from 1 to 60\n", stderr)
                exit(2)
            }
            opts.maxPerMinute = n
        case "-h", "--help":
            print("""
            usage: onenote-copier [--once] [--max-per-minute N] [--verbose]

            Copies OneNote's search index and page cache to
              \(destRoot)
            and keeps the copy updated when OneNote changes them, at most N times a
            minute (default 12, every 5 s), writing only the blocks that changed.
            --once copies one time and exits. --verbose prints a line for every copy.
            Ctrl+C stops.

            Output: one line per event (ready, writing, error, stopped). In a terminal a
            status line at the bottom shows the latest copy. "checked" is what was read
            and compared, "written" what reached the disk.
            """)
            exit(0)
        default:
            fputs("error: unknown option \(arg) (see --help)\n", stderr)
            exit(2)
        }
    }
    return opts
}

// MARK: - Log: one line per event, and on a terminal one live status line under them

let isTTY = isatty(STDOUT_FILENO) != 0
nonisolated(unsafe) var liveText = ""
nonisolated(unsafe) var lastError = ""
nonisolated(unsafe) var errorRepeats = 0

let timeFormat: DateFormatter = {
    let f = DateFormatter()
    f.dateFormat = "HH:mm:ss"
    return f
}()

func hhmmss(_ d: Date = Date()) -> String { timeFormat.string(from: d) }

func size(_ bytes: Int64) -> String {
    bytes == 0 ? "0 B" : ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)
}

func span(_ seconds: TimeInterval) -> String {
    if seconds < 1 { return "\(Int((seconds * 1000).rounded())) ms" }
    if seconds < 10 {
        let t = String(format: "%.1f", seconds)
        return (t.hasSuffix(".0") ? String(t.dropLast(2)) : t) + " s"
    }
    let s = Int(seconds.rounded())
    if s < 60 { return "\(s) s" }
    if s < 3600 { return "\(s / 60) min" }
    return "\(s / 3600) h \(s % 3600 / 60) min"
}

func plural(_ n: Int, _ one: String, _ many: String? = nil) -> String { "\(n) \(n == 1 ? one : many ?? one + "s")" }

func terminalWidth() -> Int {
    var w = winsize()
    return ioctl(STDOUT_FILENO, TIOCGWINSZ, &w) == 0 && w.ws_col > 0 ? Int(w.ws_col) : 100
}

func clearLive() {
    if isTTY && !liveText.isEmpty { fputs("\r\u{1B}[2K", stdout) }
}

func drawLive() {
    guard isTTY, !liveText.isEmpty else { return }
    let text = String(liveText.prefix(max(10, terminalWidth() - 1)))  // one row, so \r can redraw it
    fputs("\r\u{1B}[2K\u{1B}[2m\(text)\u{1B}[0m", stdout)
    fflush(stdout)
}

// The live status line (terminal only): replaced in place, never scrolls.
func live(_ text: String) {
    liveText = text
    drawLive()
}

// "10:00:02  label    text" on a line of its own, above the live line. Errors go to stderr.
func event(_ label: String, _ text: String, error: Bool = false) {
    clearLive()
    let line = "\(hhmmss())  \(label.padding(toLength: 8, withPad: " ", startingAt: 0)) \(text)\n"
    fputs(line, error ? stderr : stdout)
    fflush(error ? stderr : stdout)
    drawLive()
}

// An error, printed once; repeats of the same error are counted and reported when it changes.
func errorEvent(_ text: String) {
    if text == lastError {
        errorRepeats += 1
        return
    }
    flushErrorRepeats()
    lastError = text
    event("error", text, error: true)
}

func flushErrorRepeats() {
    if errorRepeats > 0 {
        event("error", "(the same error \(plural(errorRepeats, "more time")))", error: true)
        errorRepeats = 0
    }
}

// MARK: - Responsibility (which process macOS privacy checks apply to)

func executablePath() -> String {
    var size: UInt32 = 0
    _NSGetExecutablePath(nil, &size)
    var buf = [CChar](repeating: 0, count: Int(size))
    _NSGetExecutablePath(&buf, &size)
    var resolved = [CChar](repeating: 0, count: Int(PATH_MAX))
    if realpath(buf, &resolved) != nil { return String(cString: resolved) }
    return String(cString: buf)
}

let RTLD_DEFAULT_HANDLE = UnsafeMutableRawPointer(bitPattern: -2)

func responsiblePid(for pid: pid_t) -> pid_t? {
    typealias Fn = @convention(c) (pid_t) -> pid_t
    guard let sym = dlsym(RTLD_DEFAULT_HANDLE, "responsibility_get_pid_responsible_for_pid") else { return nil }
    return unsafeBitCast(sym, to: Fn.self)(pid)
}

nonisolated(unsafe) var childPid: pid_t = 0

// Start a copy of this program that macOS treats as responsible for itself,
// wait for it, and pass on its exit status.
func relaunchDisclaimed() -> Never {
    typealias DisclaimFn = @convention(c) (UnsafeMutablePointer<posix_spawnattr_t?>, Int32) -> Int32
    guard let sym = dlsym(RTLD_DEFAULT_HANDLE, "responsibility_spawnattrs_setdisclaim") else {
        fputs("error: this macOS can't start a process with its own privacy permissions\n", stderr)
        exit(1)
    }
    let setDisclaim = unsafeBitCast(sym, to: DisclaimFn.self)

    var attr: posix_spawnattr_t?
    posix_spawnattr_init(&attr)
    defer { posix_spawnattr_destroy(&attr) }
    guard setDisclaim(&attr, 1) == 0 else {
        fputs("error: couldn't set up the relaunch\n", stderr)
        exit(1)
    }

    var env = ProcessInfo.processInfo.environment
    env[childMarker] = "1"
    let cArgs: [UnsafeMutablePointer<CChar>?] = CommandLine.arguments.map { strdup($0) } + [nil]
    let cEnv: [UnsafeMutablePointer<CChar>?] = env.map { strdup("\($0.key)=\($0.value)") } + [nil]

    let exe = executablePath()
    let rc = posix_spawn(&childPid, exe, nil, &attr, cArgs, cEnv)
    guard rc == 0 else {
        fputs("error: couldn't relaunch: \(String(cString: strerror(rc)))\n", stderr)
        exit(1)
    }

    // Pass stop signals on to the child; it finishes its current copy and exits.
    for sig in [SIGINT, SIGTERM, SIGHUP] {
        signal(sig) { s in kill(childPid, s) }
    }
    var status: Int32 = 0
    while waitpid(childPid, &status, 0) == -1 && errno == EINTR {}
    let termSignal = status & 0x7f
    exit(termSignal == 0 ? (status >> 8) & 0xff : 128 + termSignal)
}

// MARK: - Finding the databases

enum SourceProblem: Error {
    case noPermission
    case missing
    case other(String)
}

func checkSourceReadable() -> SourceProblem? {
    guard let dir = opendir(sourceRoot) else {
        switch errno {
        case EPERM, EACCES: return .noPermission
        case ENOENT: return .missing
        default: return .other(String(cString: strerror(errno)))
        }
    }
    closedir(dir)
    return nil
}

func realRoot() -> String? {
    var resolved = [CChar](repeating: 0, count: Int(PATH_MAX))
    return realpath(sourceRoot, &resolved) != nil ? String(cString: resolved) : nil
}

func isRegularFileInsideSource(_ path: String, root: String?) -> Bool {
    var st = stat()
    guard let root, lstat(path, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else { return false }
    var resolved = [CChar](repeating: 0, count: Int(PATH_MAX))
    guard realpath(path, &resolved) != nil else { return false }
    return String(cString: resolved).hasPrefix(root + "/")
}

// Files found in OneNote's folder, as paths relative to sourceRoot, and the folders that were
// listed. Only listed folders are pruned, so a folder that could not be read keeps its copies.
struct Listing {
    var files: [String] = []
    var folders: Set<String> = []
}

func list(_ folders: (String) -> [String], keep: (String) -> Bool) -> Listing {
    let fm = FileManager.default
    var out = Listing()
    guard let children = try? fm.contentsOfDirectory(atPath: sourceRoot), let root = realRoot() else { return out }
    for child in children.sorted() {
        for rel in folders(child) {
            guard let files = try? fm.contentsOfDirectory(atPath: sourceRoot + "/" + rel) else { continue }
            out.folders.insert(rel)
            for file in files.sorted() where keep(file) {
                if isRegularFileInsideSource(sourceRoot + "/" + rel + "/" + file, root: root) {
                    out.files.append(rel + "/" + file)
                }
            }
        }
    }
    return out
}

// Like "15.0/FullTextSearchIndex/abc.db".
func findDatabases() -> Listing {
    list({ [$0 + "/FullTextSearchIndex"] }, keep: { $0.hasSuffix(".db") })
}

// MARK: - Working cache (15.0/cache): plain file copies of changed files

// Relative paths like "15.0/cache/000000C0.bin", for every regular file in each cache folder
// and its tmp folder. OneNote keeps a page it is writing in cache/tmp (a new page can live there
// for hours) and moves it into cache later.
func findCacheFiles() -> Listing {
    list({ [$0 + "/cache", $0 + "/cache/tmp"] }, keep: { !$0.hasPrefix(".") })
}

// Removes copies whose file is gone from OneNote's folder (deleted, or moved from cache/tmp into
// cache), in the listed folders only, including ones left from before this run and leftover
// ".partial" files. Returns how many it removed.
func prune(_ listings: [Listing]) -> Int {
    let fm = FileManager.default
    var keep = Set<String>(), folders = Set<String>()
    for l in listings { keep.formUnion(l.files); folders.formUnion(l.folders) }
    var removed = 0
    for rel in folders.sorted() {
        guard let copies = try? fm.contentsOfDirectory(atPath: destRoot + "/" + rel) else { continue }
        for file in copies where !keep.contains(rel + "/" + file) {
            var st = stat()
            let path = destRoot + "/" + rel + "/" + file
            guard lstat(path, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else { continue }  // tmp/ is a folder
            if unlink(path) == 0 { removed += 1 }
        }
    }
    return removed
}

func fileStamp(_ path: String) -> String? {
    var st = stat()
    guard stat(path, &st) == 0 else { return nil }
    return "\(st.st_mtimespec.tv_sec).\(st.st_mtimespec.tv_nsec):\(st.st_size)"
}

struct CacheCopy {
    var copied = 0
    var bytes: Int64 = 0    // size of the files that changed
    var written: Int64 = 0  // bytes actually written (only changed blocks)
    var failed = 0
    var pagesChanged = 0         // page files that got new bytes
    var pageBytes: Int64 = 0     // bytes written to page files
    var others: [String] = []    // non-page files copied
}

// Page files hold a page node: its record type (0x6000B) or a property only page nodes have
// (0x24001D5F, for small pages with no record headers). Every page file in the cache had one
// of the two and almost no other files had either.
let pageMarkers = [Data([0x0B, 0x00, 0x06, 0x00]), Data([0x5F, 0x1D, 0x00, 0x24])]
func looksLikePage(_ data: Data) -> Bool { pageMarkers.contains { data.range(of: $0) != nil } }

// MARK: - Writing only what changed


let blockSize = 65_536

// Puts `data` at `dst`, writing only the blocks that differ from the copy already there: clone
// the copy (APFS copy-on-write: the clone shares its blocks, so it costs no data writes),
// overwrite the changed blocks in the clone, set its length, and rename it over the copy, so a
// reader always sees a whole old or a whole new file. Falls back to writing the whole file when
// there is no copy yet or the volume can't clone. Returns the bytes written.
func writeChanged(_ data: Data, to dst: String) throws -> Int64 {
    let tmp = dst + ".partial"
    unlink(tmp)
    func whole() throws -> Int64 {
        try data.write(to: URL(fileURLWithPath: dst), options: .atomic)
        return Int64(data.count)
    }
    guard !data.isEmpty, let old = FileManager.default.contents(atPath: dst), !old.isEmpty else { return try whole() }
    // Identical: leave the copy alone, so its modification time (which tells the MCP server to
    // decode the page again) does not change. OneNote often rewrites a file without changing it.
    if old == data { return 0 }
    guard clonefile(dst, tmp, 0) == 0 else { return try whole() }
    let fd = open(tmp, O_WRONLY)
    guard fd >= 0 else { unlink(tmp); return try whole() }
    var written: Int64 = 0
    var ok = true
    data.withUnsafeBytes { (new: UnsafeRawBufferPointer) in
        old.withUnsafeBytes { (prev: UnsafeRawBufferPointer) in
            var off = 0
            while off < new.count {
                let n = min(blockSize, new.count - off)
                let same = off + n <= prev.count && memcmp(new.baseAddress! + off, prev.baseAddress! + off, n) == 0
                if !same {
                    if pwrite(fd, new.baseAddress! + off, n, off_t(off)) != n { ok = false; break }
                    written += Int64(n)
                }
                off += n
            }
        }
    }
    if ok && ftruncate(fd, off_t(data.count)) != 0 { ok = false }
    if close(fd) != 0 { ok = false }
    guard ok, rename(tmp, dst) == 0 else { unlink(tmp); return try whole() }
    return written
}

// Copies cache files whose size or modification time changed since `done`, and forgets files
// OneNote deleted (prune removes their copies). OneNote rewrites these files in place, so a copy
// is kept only if the file did not change while it was being read; otherwise it is retried.
func syncCache(_ files: [String], all: [String]? = nil, done: inout [String: String],
               isPage: inout [String: Bool]) -> CacheCopy {
    var result = CacheCopy()
    let fm = FileManager.default
    // Each file's buffers are freed when its pool drains: this program has no run loop, so
    // without a pool they would stay until it exits (tens of MB per copy of a large page).
    for rel in files { autoreleasepool {
        let src = sourceRoot + "/" + rel
        guard let before = fileStamp(src), done[rel] != before else { return }
        var ok = false
        var stamp = before
        for _ in 0..<3 {
            guard let data = fm.contents(atPath: src), let after = fileStamp(src) else { break }
            if after == stamp {
                let dst = destRoot + "/" + rel
                do {
                    try fm.createDirectory(atPath: (dst as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
                    let w = try writeChanged(data, to: dst)
                    let page = looksLikePage(data)
                    isPage[rel] = page
                    result.written += w
                    if page && w > 0 { result.pagesChanged += 1; result.pageBytes += w }
                    if !page { result.others.append(rel) }
                    ok = true
                    result.bytes += Int64(data.count)
                } catch {
                    errorEvent("can't write the copy of \(rel): \(error.localizedDescription)")
                }
                break
            }
            stamp = after
            usleep(100_000)
        }
        if ok {
            done[rel] = stamp
            result.copied += 1
        } else {
            result.failed += 1
        }
    } }
    let present = Set(all ?? files)
    for rel in done.keys where !present.contains(rel) {
        done.removeValue(forKey: rel)
        isPage.removeValue(forKey: rel)
    }
    return result
}

// MARK: - Heartbeat, so the MCP server knows the copier is running

// What this run has done, for the log and the heartbeat.
struct Totals {
    var copies = 0          // passes that found changes
    var checked: Int64 = 0  // bytes read and compared
    var written: Int64 = 0  // bytes written (changed blocks only)
    var retries = 0         // files that changed while being read, retried on the next pass
}

func writeHeartbeat(maxPerMinute: Int, run: Totals = Totals(), lastChange: Date? = nil) {
    var beat: [String: Any] = ["pid": Int(getpid()), "time": iso.string(from: Date()), "maxPerMinute": maxPerMinute,
                               "copies": run.copies, "bytesChecked": run.checked, "bytesWritten": run.written]
    if let lastChange { beat["lastChange"] = iso.string(from: lastChange) }
    if let data = try? JSONSerialization.data(withJSONObject: beat, options: [.sortedKeys]) {
        try? FileManager.default.createDirectory(atPath: destRoot, withIntermediateDirectories: true)
        try? data.write(to: URL(fileURLWithPath: destRoot + "/heartbeat.json"), options: .atomic)
    }
}

func removeHeartbeat() {
    unlink(destRoot + "/heartbeat.json")
}

// Records why the copier stopped, so the MCP server can tell a clean stop from the copier
// being killed. Removed when the copier starts.
func writeStopRecord(signal sig: Int32) {
    let names: [Int32: String] = [SIGINT: "SIGINT", SIGTERM: "SIGTERM", SIGHUP: "SIGHUP", parentGone: "PARENT"]
    let record: [String: Any] = ["time": iso.string(from: Date()), "signal": names[sig] ?? "\(sig)"]
    if let data = try? JSONSerialization.data(withJSONObject: record, options: [.sortedKeys]) {
        try? data.write(to: URL(fileURLWithPath: destRoot + "/stopped.json"), options: .atomic)
    }
}

// Changes when any database, or its WAL or rollback journal, changes.
func signature(of databases: [String]) -> String {
    var parts: [String] = []
    for rel in databases {
        for suffix in ["", "-wal", "-journal"] {
            var st = stat()
            if stat(sourceRoot + "/" + rel + suffix, &st) == 0 {
                parts.append("\(rel)\(suffix):\(st.st_mtimespec.tv_sec).\(st.st_mtimespec.tv_nsec):\(st.st_size)")
            }
        }
    }
    return parts.joined(separator: "|")
}

// MARK: - Copying

struct CopyResult {
    let rel: String
    let bytes: Int64    // the copy's size
    let written: Int64  // bytes actually written (only changed blocks)
    let sourceModified: Date
}

struct CopyFailure: Error {
    let message: String
}

func sqliteMessage(_ db: OpaquePointer?) -> String {
    db.flatMap { String(cString: sqlite3_errmsg($0)) } ?? "unknown SQLite error"
}

// A consistent copy through SQLite's online backup, so changes still in the WAL file are
// included. The source is opened read-only. The backup goes into memory, and only the blocks
// that differ from the previous copy are written (writeChanged).
func copyDatabase(_ rel: String) throws -> CopyResult {
    let src = sourceRoot + "/" + rel
    let dst = destRoot + "/" + rel
    let fm = FileManager.default
    try fm.createDirectory(atPath: (dst as NSString).deletingLastPathComponent, withIntermediateDirectories: true)

    var source: OpaquePointer?
    let uri = URL(fileURLWithPath: src).absoluteString + "?mode=ro"
    guard sqlite3_open_v2(uri, &source, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, nil) == SQLITE_OK else {
        defer { sqlite3_close(source) }
        throw CopyFailure(message: "can't open \(rel): \(sqliteMessage(source))")
    }
    defer { sqlite3_close(source) }
    sqlite3_busy_timeout(source, 5000)

    var mem: OpaquePointer?
    guard sqlite3_open(":memory:", &mem) == SQLITE_OK else {
        defer { sqlite3_close(mem) }
        throw CopyFailure(message: "can't open a database in memory for \(rel): \(sqliteMessage(mem))")
    }
    defer { sqlite3_close(mem) }

    guard let backup = sqlite3_backup_init(mem, "main", source, "main") else {
        throw CopyFailure(message: "can't start copying \(rel): \(sqliteMessage(mem))")
    }
    var rc: Int32 = SQLITE_OK
    var busyTries = 0
    repeat {
        rc = sqlite3_backup_step(backup, -1)
        if rc == SQLITE_BUSY || rc == SQLITE_LOCKED {
            busyTries += 1
            sqlite3_sleep(100)
        }
    } while (rc == SQLITE_OK || rc == SQLITE_BUSY || rc == SQLITE_LOCKED) && busyTries < 50
    sqlite3_backup_finish(backup)
    guard rc == SQLITE_DONE else {
        throw CopyFailure(message: "copying \(rel) failed: \(rc == SQLITE_BUSY ? "OneNote kept it locked" : sqliteMessage(mem))")
    }

    var size: sqlite3_int64 = 0
    guard let bytes = sqlite3_serialize(mem, "main", &size, 0) else {
        throw CopyFailure(message: "can't read back the copy of \(rel): \(sqliteMessage(mem))")
    }
    var data = Data(bytes: bytes, count: Int(size))
    sqlite3_free(bytes)
    // A plain single-file database, so readers never need -wal or -shm files: header bytes 18
    // and 19 (file format write and read versions) are 1 for a rollback journal, 2 for WAL.
    if data.count > 19 {
        data[18] = 1
        data[19] = 1
    }
    let written = try writeChanged(data, to: dst)

    var modified = (try? fm.attributesOfItem(atPath: src)[.modificationDate] as? Date) ?? Date.distantPast
    for suffix in ["-wal", "-journal"] {
        if let date = try? fm.attributesOfItem(atPath: src + suffix)[.modificationDate] as? Date, date > modified {
            modified = date
        }
    }
    return CopyResult(rel: rel, bytes: Int64(data.count), written: written, sourceModified: modified)
}

let iso: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime]
    return f
}()

// manifest.json next to the copies, so readers can say how fresh they are.
func writeManifest(_ results: [CopyResult], copiedAt: Date) throws {
    let manifest: [String: Any] = [
        "copiedAt": iso.string(from: copiedAt),
        "source": sourceRoot,
        "databases": results.map {
            ["path": $0.rel, "bytes": $0.bytes, "sourceModified": iso.string(from: $0.sourceModified)] as [String: Any]
        },
    ]
    let data = try JSONSerialization.data(withJSONObject: manifest, options: [.prettyPrinted, .sortedKeys])
    try data.write(to: URL(fileURLWithPath: destRoot + "/manifest.json"), options: .atomic)
}


// Copies the given databases (the ones that changed) and rewrites the manifest with every database
// copied so far: (copied without error, the ones that did, those that got new bytes, bytes checked,
// bytes written).
func copyDatabases(_ databases: [String], known: inout [String: CopyResult])
    -> (ok: Bool, copied: [String], changed: Int, checked: Int64, written: Int64) {
    let start = Date()
    var results: [CopyResult] = []
    var ok = true
    for rel in databases { autoreleasepool {
        do {
            results.append(try copyDatabase(rel))
        } catch let failure as CopyFailure {
            errorEvent(failure.message)
            ok = false
        } catch {
            errorEvent("\(rel): \(error.localizedDescription)")
            ok = false
        }
    } }
    for r in results { known[r.rel] = r }
    if !results.isEmpty {
        do { try writeManifest(known.values.sorted { $0.rel < $1.rel }, copiedAt: start) } catch {
            errorEvent("can't write manifest.json: \(error.localizedDescription)")
            ok = false
        }
    }
    return (ok, results.map(\.rel), results.filter { $0.written > 0 }.count,
            results.reduce(0) { $0 + $1.bytes }, results.reduce(0) { $0 + $1.written })
}

// MARK: - Main

nonisolated(unsafe) var stopRequested: Int32 = 0
let parentGone: Int32 = -1  // stopRequested when the relaunching parent process is gone

// Holds an exclusive lock on destRoot/.copier.lock for as long as this process lives (macOS drops
// it when the process ends, however it ends). Returns nil when taken, or the other copier's
// process ID (nil inside when unknown) when another copier holds it.
nonisolated(unsafe) var lockFD: Int32 = -1
func takeLock() -> Int?? {
    try? FileManager.default.createDirectory(atPath: destRoot, withIntermediateDirectories: true)
    let fd = open(destRoot + "/.copier.lock", O_RDWR | O_CREAT, 0o644)
    guard fd >= 0 else { return nil }  // can't make the lock file: run unguarded rather than not at all
    if flock(fd, LOCK_EX | LOCK_NB) != 0 {
        var buf = [UInt8](repeating: 0, count: 32)
        let n = pread(fd, &buf, buf.count, 0)
        close(fd)
        return .some(n > 0 ? Int(String(decoding: buf[0..<n], as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)) : nil)
    }
    let pid = "\(getpid())\n"
    ftruncate(fd, 0)
    _ = pid.withCString { pwrite(fd, $0, strlen($0), 0) }
    lockFD = fd
    return nil
}

func explain(_ problem: SourceProblem) {
    switch problem {
    case .noPermission:
        fputs("""
        Can't read OneNote's folder: macOS blocked it (Operation not permitted).
        Give Full Disk Access to this program only, not to Terminal:
          System Settings > Privacy & Security > Full Disk Access > + > \(executablePath())
        Then run it again. Rebuilding the program means granting it again.

        """, stderr)
    case .missing:
        fputs("Can't find OneNote's folder at\n  \(sourceRoot)\nOpen OneNote for Mac once, then run this again.\n", stderr)
    case .other(let message):
        fputs("Can't read OneNote's folder: \(message)\n", stderr)
    }
}

let burstGap: TimeInterval = 60  // a minute without changes ends a burst of writing
let copyingShown: TimeInterval = 0.5  // the status line's "↻ copying…", at least (terminal only)
let copiedShown: TimeInterval = 1     // then "✓ copied ...", before the resting "· watching" line
let otherEvery: TimeInterval = 60     // non-page files OneNote keeps rewriting: copied at most this often

func run() -> Int32 {
    let opts = parseOptions()
    setvbuf(stdout, nil, _IOLBF, 0)

    let mine = getpid()
    let home = realHome()
    let shown = destRoot.hasPrefix(home) ? "~" + destRoot.dropFirst(home.count) : destRoot
    let every = 60.0 / Double(opts.maxPerMinute)
    print("onenote-copier  every \(span(every)) → \(shown)" + (opts.once ? "" : "  (Ctrl+C stops)"))
    if let responsible = responsiblePid(for: mine), responsible != mine {
        event("warning", "macOS checks process \(responsible)'s privacy permission, not this program's", error: true)
    }

    // One copier at a time: two would write the same files and remove each other's heartbeat.
    if let other = takeLock() {
        fputs("error: another onenote-copier is already running\(other.map { " (process \($0))" } ?? ""). "
              + "Stop it first (Ctrl+C in its window).\n", stderr)
        return 1
    }

    if let problem = checkSourceReadable() {
        explain(problem)
        return 1
    }

    var cacheDone: [String: String] = [:]

    if opts.once {
        let databases = findDatabases()
        if databases.files.isEmpty {
            fputs("No FullTextSearchIndex databases found in OneNote's folder.\n", stderr)
            return 1
        }
        let start = Date()
        var known: [String: CopyResult] = [:], isPage: [String: Bool] = [:]
        let d = copyDatabases(databases.files, known: &known)
        let cache = findCacheFiles()
        let r = syncCache(cache.files, done: &cacheDone, isPage: &isPage)
        let removed = prune([databases, cache])
        event("copied", "\(plural(d.copied.count, "database")) + \(plural(r.copied, "file")) · \(size(d.checked + r.bytes)) checked · "
              + "\(size(d.written + r.written)) written · \(span(Date().timeIntervalSince(start)))"
              + (removed > 0 ? " · \(plural(removed, "old copy", "old copies")) removed" : "")
              + (r.failed > 0 ? " · \(plural(r.failed, "file")) kept changing" : ""))
        flushErrorRepeats()
        return d.ok && r.failed == 0 ? 0 : 1
    }

    for sig in [SIGINT, SIGTERM, SIGHUP] {
        signal(sig) { s in stopRequested = s }
    }
    unlink(destRoot + "/stopped.json")
    // The relaunching parent waits for this process and passes on Ctrl+C. If it is killed
    // (kill -9), nothing could stop this one from a terminal any more, so it stops too.
    let parent = getppid()

    let started = Date()
    var run = Totals()
    var burst: Totals? = nil  // the current burst of edits
    var burstStart = Date(), lastChange: Date? = nil
    var lastCopy = Date.distantPast
    var lastBeat = Date.distantPast
    var warnedEmpty = false
    var ready = false

    func endBurst() {
        guard let b = burst, let last = lastChange else { return }
        let when = hhmmss(burstStart) == hhmmss(last) ? hhmmss(last) : "\(hhmmss(burstStart))–\(hhmmss(last))"
        event("writing", "\(when) · \(plural(b.copies, "copy", "copies")) · "
              + "\(size(b.checked)) checked · \(size(b.written)) written"
              + (b.retries > 0 ? " · \(plural(b.retries, "retry", "retries"))" : ""))
        burst = nil
    }

    var copiedShownUntil = Date.distantPast  // "✓ copied" stays up this long, then the resting line
    var dbDone: [String: String] = [:]         // each database's stamp when last copied
    var dbKnown: [String: CopyResult] = [:]    // for the manifest
    var isPage: [String: Bool] = [:]           // learned when a file is first read
    var otherCopied: [String: Date] = [:]      // when each non-page file was last copied
    while stopRequested == 0 { autoreleasepool {
        if getppid() != parent {
            stopRequested = parentGone
            return
        }
        if Date().timeIntervalSince(lastBeat) >= 5 {
            writeHeartbeat(maxPerMinute: opts.maxPerMinute, run: run, lastChange: lastChange)
            lastBeat = Date()
        }
        let dbListing = findDatabases(), cacheListing = findCacheFiles()
        let databases = dbListing.files, cacheFiles = cacheListing.files
        if databases.isEmpty && cacheFiles.isEmpty {
            if !warnedEmpty {
                event("waiting", "no OneNote files yet")
                warnedEmpty = true
            }
        } else {
            warnedEmpty = false
            let now = Date()
            let changedDbs = databases.filter { dbDone[$0] != signature(of: [$0]) }
            // OneNote rewrites some non-page files (00000000.bin, 00000002.bin, header) every few
            // seconds while it is in use, without page content: copy those at most once a minute.
            let due = cacheFiles.filter { rel in
                cacheDone[rel] != fileStamp(sourceRoot + "/" + rel)
                    && (isPage[rel] != false || now.timeIntervalSince(otherCopied[rel] ?? .distantPast) >= otherEvery)
            }
            let listed = Set(cacheFiles), dbListed = Set(databases)
            let goneDbs = dbDone.keys.filter { !dbListed.contains($0) }
            let deleted = !goneDbs.isEmpty || cacheDone.keys.contains { !listed.contains($0) }
            if (!changedDbs.isEmpty || !due.isEmpty || deleted || !ready) && now.timeIntervalSince(lastCopy) >= every {
                lastCopy = now
                live("↻ copying…")
                var checked: Int64 = 0, written: Int64 = 0, newBytes: Int64 = 0
                var dbs = 0, pages = 0, retries = 0
                if !changedDbs.isEmpty {
                    let stamps = Dictionary(uniqueKeysWithValues: changedDbs.map { ($0, signature(of: [$0])) })
                    let d = copyDatabases(changedDbs, known: &dbKnown)
                    for rel in d.copied { dbDone[rel] = stamps[rel] }
                    dbs = d.changed; checked += d.checked; written += d.written; newBytes += d.written
                }
                let r = syncCache(due, all: cacheFiles, done: &cacheDone, isPage: &isPage)
                for rel in r.others { otherCopied[rel] = now }
                for rel in goneDbs { dbDone.removeValue(forKey: rel); dbKnown.removeValue(forKey: rel) }
                if !goneDbs.isEmpty {
                    do { try writeManifest(dbKnown.values.sorted { $0.rel < $1.rel }, copiedAt: now) } catch {
                        errorEvent("can't write manifest.json: \(error.localizedDescription)")
                    }
                }
                // copies of deleted files go, including ones left from before this run (first pass)
                let removed = prune([dbListing, cacheListing])
                pages = r.pagesChanged; checked += r.bytes; written += r.written; newBytes += r.pageBytes
                retries = r.failed
                let ms = Int(Date().timeIntervalSince(lastCopy) * 1000)
                let what = [dbs > 0 ? plural(dbs, "database") : nil, pages > 0 ? plural(pages, "page") : nil,
                            removed > 0 ? plural(removed, "deleted file") : nil]
                    .compactMap { $0 }.joined(separator: " + ")
                let summary = "\(what.isEmpty ? "nothing new" : what) · \(size(checked)) checked · \(size(newBytes)) written"
                    + (retries > 0 ? " · \(plural(retries, "file")) changing, retrying" : "")
                let fresh = newBytes > 0 || removed > 0  // only page or index changes count as a copy
                let first = !ready  // the first pass: brings the snapshot up to date, not a change
                if first {
                    ready = true
                    event("ready", "\(plural(databases.count, "database")) + \(plural(r.copied, "file")) · "
                          + "\(size(checked)) checked · \(size(written)) written · \(span(Double(ms) / 1000))"
                          + (removed > 0 ? " · \(plural(removed, "old copy", "old copies")) removed" : ""))
                } else if fresh {
                    if burst == nil { burst = Totals(); burstStart = lastCopy }
                    burst!.copies += 1; burst!.checked += checked; burst!.written += newBytes
                    burst!.retries += retries
                    lastChange = lastCopy
                    if opts.verbose { event("copy", "\(summary) · \(ms) ms") }
                } else if opts.verbose {
                    event("check", "nothing new (\(plural(r.copied + dbs, "file")) rewritten unchanged or not pages)")
                }
                if fresh && !first { run.copies += 1 }
                run.checked += checked; run.written += written; run.retries += retries
                if isTTY && fresh {
                    // A copy takes milliseconds: hold "copying" half a second so it can be seen, then
                    // show what was copied for a second.
                    let held = Date().timeIntervalSince(lastCopy)
                    if held < copyingShown { usleep(useconds_t((copyingShown - held) * 1_000_000)) }
                    live("✓ copied \(hhmmss(lastCopy))  \(summary) · \(ms) ms")
                    copiedShownUntil = Date().addingTimeInterval(copiedShown)
                }
            }
        }
        if let last = lastChange, burst != nil, Date().timeIntervalSince(last) >= burstGap { endBurst() }
        if isTTY && ready && Date() >= copiedShownUntil {
            let total = "this run: \(plural(run.copies, "copy", "copies")), \(size(run.written)) written"
            if let last = lastChange {
                live("· watching  last copy \(hhmmss(last)) (\(span(Date().timeIntervalSince(last))) ago)  ·  \(total)")
            } else {
                live("· watching  no changes since start (\(hhmmss(started)))  ·  \(total)")
            }
        }
        // Check for changes about once a second, for Ctrl+C more often, and wake early when "✓ copied"
        // has been up long enough to give way to the resting line.
        for _ in 0..<4 where stopRequested == 0 && getppid() == parent {
            usleep(250_000)
            if isTTY && liveText.hasPrefix("✓ copied") && Date() >= copiedShownUntil { break }
        }
    } }
    endBurst()
    flushErrorRepeats()
    clearLive()
    liveText = ""
    removeHeartbeat()
    writeStopRecord(signal: Int32(stopRequested))
    let why = [SIGINT: "Ctrl+C", SIGHUP: "Terminal closed", SIGTERM: "asked to quit",
               parentGone: "the program that started it ended"][Int32(stopRequested)] ?? "signal \(stopRequested)"
    event("stopped", "\(why) · ran \(span(Date().timeIntervalSince(started))) · "
          + "\(plural(run.copies, "copy", "copies")) · \(size(run.written)) written")
    return 0
}

if ProcessInfo.processInfo.environment[childMarker] == nil {
    relaunchDisclaimed()
}
exit(run())
