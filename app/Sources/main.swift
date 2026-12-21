import SwiftUI
import AppKit
import UniformTypeIdentifiers

// MARK: - 数据模型

enum DocStatus {
    case added, scanning, ready, replacing, replaced, restoring, restored

    var label: String {
        switch self {
        case .added: return "待识别"
        case .scanning: return "识别中…"
        case .ready: return "待替换"
        case .replacing: return "替换中…"
        case .replaced: return "已替换"
        case .restoring: return "还原中…"
        case .restored: return "已还原"
        }
    }
    var color: Color {
        switch self {
        case .added: return .secondary
        case .scanning, .replacing, .restoring: return .accentColor
        case .ready: return .orange
        case .replaced: return .green
        case .restored: return .blue
        }
    }
    var icon: String {
        switch self {
        case .added: return "doc.text"
        case .scanning, .replacing, .restoring: return "gearshape.2"
        case .ready: return "list.bullet.rectangle"
        case .replaced: return "checkmark.seal.fill"
        case .restored: return "arrow.uturn.backward.circle.fill"
        }
    }
    var isWorking: Bool {
        self == .scanning || self == .replacing || self == .restoring
    }
}

struct DocItem: Identifiable {
    let id = UUID()
    let url: URL
    var status: DocStatus = .added
    var message: String = ""
    var outputURL: URL? = nil
    var restoredURL: URL? = nil
    var terms: Int = 0
    var hits: Int = 0

    var mapURL: URL {
        url.deletingLastPathComponent()
            .appendingPathComponent(url.deletingPathExtension().lastPathComponent + "_映射.md")
    }
    var candURL: URL {
        url.deletingLastPathComponent()
            .appendingPathComponent(url.deletingPathExtension().lastPathComponent + "_候选.json")
    }
    var displayURL: URL? { restoredURL ?? outputURL }
}

struct CandidateRow: Identifiable, Codable {
    var id: UUID = UUID()
    var enabled: Bool = true
    var type: String = ""
    var orig: String = ""
    var repl: String = ""
    var count: Int = 0
    var source: String = ""

    enum CodingKeys: String, CodingKey { case enabled, type, orig, repl, count, source }
}

let kMapHeader = "# 原名-改后名字-出现次数（改中间的化名即可自定义；删掉某行或行首加 # 表示不替换）"
let kTypeOrder = ["人名", "地名", "公司", "住址", "手机", "身份证", "产权证", "编号"]

// MARK: - 引擎调用

enum Engine {
    static let fm = FileManager.default

    static var resourceDir: URL { Bundle.main.resourceURL ?? URL(fileURLWithPath: ".") }

    /// 引擎脚本：默认用 App 包内的 engine/batch_replace.py；开发调试可用 FILEHELPER_ENGINE 覆盖
    static var enginePath: String {
        if let p = ProcessInfo.processInfo.environment["FILEHELPER_ENGINE"], fm.fileExists(atPath: p) { return p }
        return resourceDir.appendingPathComponent("engine/batch_replace.py").path
    }

    /// 随 App 打包的第三方依赖目录（可选；不存在时使用 Python 环境自身的 site-packages）
    static var pylibPath: String {
        resourceDir.appendingPathComponent("engine/pylib").path
    }

    /// 长期表：每次识别自动沿用的固定替换项，与引擎保持一致
    static var longtermURL: URL {
        fm.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/文件助手/长期表.md")
    }

    /// 历史记录：记录每次替换/还原用过的映射表路径，用于还原时定位映射表
    static var historyURL: URL {
        fm.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/文件助手/history.json")
    }

    /// 运行引擎的 Python：优先环境变量 FILEHELPER_PYTHON，其次 App 内置运行时（Resources/python），最后系统 python3
    static var pythonPath: String {
        if let p = ProcessInfo.processInfo.environment["FILEHELPER_PYTHON"], fm.isExecutableFile(atPath: p) { return p }
        let bundled = resourceDir.appendingPathComponent("python/bin/python3").path
        if fm.isExecutableFile(atPath: bundled) { return bundled }
        for p in ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
        where fm.isExecutableFile(atPath: p) { return p }
        return "/usr/bin/python3"
    }

    /// 同步执行引擎（必须在后台线程调用），返回 (退出码, 合并后的输出)
    static func run(_ args: [String]) -> (Int32, String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: pythonPath)
        p.arguments = [enginePath] + args
        var env = ProcessInfo.processInfo.environment
        for k in ["NODE_OPTIONS", "PYTHONPATH", "PYTHONHOME", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING",
                  "PYTHONUTF8", "PYTHONSTARTUP", "BASH_ENV"] {
            env.removeValue(forKey: k)
        }
        env["PYTHONPATH"] = pylibPath
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONNOUSERSITE"] = "1"
        // 不往 App 包内写 __pycache__：既避免污染只读安装目录，也防止破坏代码签名封印
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["LANG"] = "en_US.UTF-8"
        env["LC_ALL"] = "en_US.UTF-8"
        p.environment = env
        p.currentDirectoryURL = URL(fileURLWithPath: NSTemporaryDirectory())

        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = pipe
        p.standardInput = FileHandle.nullDevice
        do {
            try p.run()
        } catch {
            return (-1, "无法启动本地引擎：\(error.localizedDescription)\nPython：\(pythonPath)\n引擎：\(enginePath)")
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        let out = String(data: data, encoding: .utf8) ?? String(decoding: data, as: UTF8.self)
        return (p.terminationStatus, out)
    }
}

// MARK: - AppModel

final class AppModel: ObservableObject {
    @Published var items: [DocItem] = []
    @Published var logs: String = ""
    @Published var busy: Bool = false
    @Published var currentTask: String = ""
    @Published var modelStatus: String = "检查本地模型…"
    @Published var modelOK: Bool? = nil
    @Published var samples: Int = UserDefaults.standard.object(forKey: "samples") as? Int ?? 10 {
        didSet { UserDefaults.standard.set(samples, forKey: "samples") }
    }
    @Published var onlyLongterm: Bool = UserDefaults.standard.object(forKey: "onlyLongterm") as? Bool ?? false {
        didSet { UserDefaults.standard.set(onlyLongterm, forKey: "onlyLongterm") }
    }
    @Published var longtermOpen: Bool = false
    @Published var longtermText: String = ""
    @Published var restoreOpen: Bool = false
    @Published var restoreSrc: URL? = nil
    @Published var restoreMap: URL? = nil        // 手动指定的映射表
    @Published var restoreAutoMap: URL? = nil    // 按引擎规则推断出的映射表（仅供参考）
    @Published var editorOpen: Bool = false
    @Published var mapText: String = ""
    @Published var editingMapURL: URL? = nil
    @Published var editingItemID: UUID? = nil
    @Published var candidates: [CandidateRow] = []
    @Published var editorMode: Int = 0          // 0 = 候选清单，1 = 文本编辑
    @Published var newType: String = "人名"
    @Published var newOrig: String = ""
    @Published var newRepl: String = ""
    @Published var editorDocPath: String = ""

    private let work = DispatchQueue(label: "local.filehelper.engine", qos: .userInitiated)

    // ---- 工具方法
    func log(_ s: String) {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        logs += (logs.isEmpty ? "" : "\n") + t
        if logs.count > 24000 { logs = String(logs.suffix(16000)) }
    }

    func update(_ id: UUID, _ block: (inout DocItem) -> Void) {
        guard let i = items.firstIndex(where: { $0.id == id }) else { return }
        block(&items[i])
    }

    func parseValue(_ out: String, label: String) -> String? {
        for line in out.components(separatedBy: "\n").reversed() {
            if let r = line.range(of: label + "：") {
                let v = String(line[r.upperBound...]).trimmingCharacters(in: .whitespaces)
                if !v.isEmpty { return v }
            }
        }
        return nil
    }

    func parseHits(_ out: String) -> Int? {
        for line in out.components(separatedBy: "\n").reversed() {
            let t = line.trimmingCharacters(in: .whitespaces)
            if t.hasPrefix("合计替换") {
                let digits = t.filter { $0.isNumber }
                if let n = Int(digits) { return n }
            }
        }
        return nil
    }

    func parseRestoreHits(_ out: String) -> Int {
        for line in out.components(separatedBy: "\n").reversed() {
            if let r = line.range(of: "共替换回") {
                let digits = line[r.upperBound...].drop(while: { $0 == " " }).prefix(while: { $0.isNumber })
                if let n = Int(digits) { return n }
            }
        }
        return 0
    }

    func firstError(_ out: String) -> String {
        let lines = out.components(separatedBy: "\n").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        let keys = ["找不到", "失败", "错误", "无响应", "没有", "警告", "Error", "Traceback", "缺少"]
        for line in lines.reversed() where keys.contains(where: { line.contains($0) }) {
            return line.count > 120 ? String(line.prefix(120)) + "…" : line
        }
        if let last = lines.last { return last.count > 120 ? String(last.prefix(120)) + "…" : last }
        return "未知错误"
    }

    func parseMapSummary(_ url: URL) -> (Int, Int) {
        guard let s = try? String(contentsOf: url, encoding: .utf8) else { return (0, 0) }
        var terms = 0, hits = 0
        for raw in s.components(separatedBy: .newlines) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") || line.hasPrefix("//") { continue }
            if !line.contains("-") { continue }
            terms += 1
            let tail = line.components(separatedBy: "-").last ?? ""
            let digits = tail.replacingOccurrences(of: "次", with: "").trimmingCharacters(in: .whitespaces)
            if let n = Int(digits) { hits += n }
        }
        return (terms, hits)
    }

    // ---- 模型状态
    func checkModel() {
        DispatchQueue.main.async {
            self.modelOK = nil
            self.modelStatus = "检查本地模型…"
        }
        DispatchQueue.global(qos: .utility).async {
            var ok = false
            var req = URLRequest(url: URL(string: "http://127.0.0.1:1234/v1/models")!)
            req.timeoutInterval = 4
            let sem = DispatchSemaphore(value: 0)
            URLSession.shared.dataTask(with: req) { _, resp, _ in
                if let http = resp as? HTTPURLResponse, http.statusCode == 200 { ok = true }
                sem.signal()
            }.resume()
            _ = sem.wait(timeout: .now() + 5)
            DispatchQueue.main.async {
                self.modelOK = ok
                self.modelStatus = ok ? "本地模型在线（127.0.0.1:1234）" : "本地模型离线：请先在 LM Studio 加载 Qwen3-4B"
            }
        }
    }

    // ---- 添加 / 移除文档
    func add(_ urls: [URL]) {
        for raw in urls {
            var isDir: ObjCBool = false
            if FileManager.default.fileExists(atPath: raw.path, isDirectory: &isDir), isDir.boolValue {
                let kids = (try? FileManager.default.contentsOfDirectory(at: raw, includingPropertiesForKeys: nil)) ?? []
                for k in kids.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }) { append(k) }
            } else {
                append(raw)
            }
        }
    }

    private func append(_ url: URL) {
        let ext = url.pathExtension.lowercased()
        guard ["docx", "txt", "md"].contains(ext) else { return }
        let name = url.lastPathComponent
        if name.hasSuffix("_映射.md") || name.hasPrefix(".") { return }
        let std = url.standardizedFileURL.path
        if items.contains(where: { $0.url.standardizedFileURL.path == std }) { return }
        items.append(DocItem(url: url.standardizedFileURL))
    }

    func remove(_ id: UUID) {
        guard !busy else { return }
        items.removeAll { $0.id == id }
    }

    func clear() {
        guard !busy else { return }
        items.removeAll()
        logs = ""
    }

    // ---- 排队执行引擎
    private func jobsFor(_ ids: [UUID]) -> [(UUID, URL)] {
        ids.compactMap { id in items.first(where: { $0.id == id }).map { (id, $0.url) } }
    }

    func scanAll() { runScan(ids: items.filter { $0.status == .added }.map { $0.id }) }
    func scanOne(_ id: UUID) { runScan(ids: [id]) }

    private func runScan(ids: [UUID]) {
        guard !busy, !ids.isEmpty else { return }
        let nSamples = samples
        let only = onlyLongterm
        let jobs = jobsFor(ids)
        guard !jobs.isEmpty else { return }
        busy = true
        work.async {
            for (idx, job) in jobs.enumerated() {
                DispatchQueue.main.async {
                    self.update(job.0) {
                        $0.status = .scanning
                        $0.message = only ? "正在按长期表生成映射（跳过识别）…" : "正在识别（长期表 + 规则 + 本地模型抽样 \(nSamples) 段）…"
                    }
                    self.currentTask = "\(only ? "长期表" : "识别") \(idx + 1)/\(jobs.count)：\(job.1.lastPathComponent)"
                    self.log("── \(only ? "仅用长期表" : "识别")：\(job.1.lastPathComponent)" + (only ? "（跳过规则识别与本地模型）" : "（长期表 + 规则识别 + 本地模型查漏补缺，抽样 \(nSamples) 段）") + " ──")
                }
                var argv = ["scan", job.1.path, "--samples", "\(nSamples)"]
                if only { argv.append("--only-longterm") }
                let (code, out) = Engine.run(argv)
                DispatchQueue.main.async {
                    self.log(out)
                    if code == 0 {
                        let mapURL = job.1.deletingLastPathComponent()
                            .appendingPathComponent(job.1.deletingPathExtension().lastPathComponent + "_映射.md")
                        let s = self.parseMapSummary(mapURL)
                        self.update(job.0) {
                            $0.status = .ready
                            $0.terms = s.0
                            $0.hits = s.1
                            $0.message = only
                                ? "已按长期表生成映射：\(s.0) 项，共 \(s.1) 次（未做识别；点『候选/映射』可核对）"
                                : "候选已生成：\(s.0) 项，共 \(s.1) 次（长期表项自动沿用；点『候选/映射』核对、勾选或改化名后再替换）"
                        }
                    } else {
                        self.update(job.0) { $0.status = .added; $0.message = "识别失败：\(self.firstError(out))" }
                    }
                }
            }
            DispatchQueue.main.async {
                self.busy = false
                self.currentTask = ""
                self.log("── 识别流程结束 ──")
            }
        }
    }

    func replaceAll() { runReplace(ids: items.filter { $0.status == .ready }.map { $0.id }) }
    func replaceOne(_ id: UUID) { runReplace(ids: [id]) }

    private func runReplace(ids: [UUID]) {
        guard !busy, !ids.isEmpty else { return }
        let jobs = jobsFor(ids)
        guard !jobs.isEmpty else { return }
        busy = true
        work.async {
            for (idx, job) in jobs.enumerated() {
                let mapURL = job.1.deletingLastPathComponent()
                    .appendingPathComponent(job.1.deletingPathExtension().lastPathComponent + "_映射.md")
                DispatchQueue.main.async {
                    self.update(job.0) { $0.status = .replacing; $0.message = "正在替换…" }
                    self.currentTask = "替换 \(idx + 1)/\(jobs.count)：\(job.1.lastPathComponent)"
                    self.log("── 替换：\(job.1.lastPathComponent) ──")
                }
                let (code, out) = Engine.run(["apply", job.1.path, mapURL.path])
                DispatchQueue.main.async {
                    self.log(out)
                    if code == 0 {
                        let outPath = self.parseValue(out, label: "输出文件")
                        let outURL = outPath.map { URL(fileURLWithPath: $0) }
                        let hits = self.parseHits(out) ?? self.parseMapSummary(mapURL).1
                        let s = self.parseMapSummary(mapURL)
                        self.update(job.0) {
                            $0.status = .replaced
                            $0.outputURL = outURL
                            $0.hits = hits
                            $0.terms = s.0
                            $0.message = "已替换 \(hits) 处 → \(outURL?.lastPathComponent ?? "输出文件")（原文件未改动；可继续编辑输出文件，之后按映射表还原）"
                        }
                    } else {
                        self.update(job.0) { $0.status = .ready; $0.message = "替换失败：\(self.firstError(out))" }
                    }
                }
            }
            DispatchQueue.main.async {
                self.busy = false
                self.currentTask = ""
                self.log("── 替换流程结束 ──")
            }
        }
    }

    func restoreOne(_ id: UUID) {
        guard !busy, let item = items.first(where: { $0.id == id }), item.status == .replaced else { return }
        let src = item.outputURL ?? item.url
        // 映射表优先用同名的 _映射.md；找不到就自动推断；仍找不到则打开还原面板让用户手动指定
        let fm = FileManager.default
        let guess: URL? = fm.fileExists(atPath: item.mapURL.path) ? item.mapURL : detectMapPath(for: src)
        guard let map = guess else {
            log("找不到映射表，已打开还原面板，请手动选择要使用的 _映射.md。")
            openRestorePanel(for: src)
            return
        }
        busy = true
        currentTask = "还原：\(src.lastPathComponent)"
        log("── 还原（按映射表反向替换）：\(src.lastPathComponent) ──")
        work.async {
            let (code, out) = Engine.run(["restore", src.path, "--map", map.path])
            DispatchQueue.main.async {
                self.log(out)
                if code == 0, let p = self.parseValue(out, label: "还原文件") {
                    let u = URL(fileURLWithPath: p)
                    let total = self.parseRestoreHits(out)
                    if total == 0 {
                        self.update(id) {
                            $0.status = .replaced
                            $0.outputURL = u
                            $0.message = "未还原任何内容：映射表里的化名在该文档中没出现（可能选错了映射表）。输出文件：\(u.lastPathComponent)"
                        }
                    } else {
                        self.update(id) {
                            $0.status = .restored
                            $0.restoredURL = u
                            $0.message = "已还原 → \(u.lastPathComponent)（按映射表把 \(total) 处化名换回原名，保留了你对文件的修改）"
                        }
                    }
                } else {
                    self.update(id) { $0.message = "还原失败：\(self.firstError(out))" }
                }
                self.busy = false
                self.currentTask = ""
            }
        }
    }

    /// 独立还原：直接选一个「替换后」的文件，按映射表反向替换回原名。
    /// 映射表可手动指定；未指定时由引擎自动定位（历史记录 > 同目录 _映射.md > 长期表兜底）。
    func restoreFile(_ url: URL, map: URL?) {
        guard !busy else { return }
        busy = true
        currentTask = "还原：\(url.lastPathComponent)"
        log("── 还原（按映射表反向替换）：\(url.lastPathComponent) ──")
        var argv = ["restore", url.path]
        if let m = map { argv += ["--map", m.path] }
        work.async {
            let (code, out) = Engine.run(argv)
            DispatchQueue.main.async {
                self.log(out)
                if code == 0, let p = self.parseValue(out, label: "还原文件") {
                    let u = URL(fileURLWithPath: p)
                    let total = self.parseRestoreHits(out)
                    var item = DocItem(url: url.standardizedFileURL)
                    item.restoredURL = u
                    item.hits = total
                    if total == 0 {
                        // 0 处还原：通常是映射表与文档不匹配，如实提示并保留“还原”按钮以便换表重来
                        item.status = .replaced
                        item.outputURL = u
                        item.message = "未还原任何内容：所选映射表里的化名在该文档中没出现（可能选错了映射表）。输出文件：\(u.lastPathComponent)"
                    } else {
                        item.status = .restored
                        item.message = "已还原 → \(u.lastPathComponent)（按映射表把 \(total) 处化名换回原名，保留了你对文件的修改）"
                    }
                    let std = url.standardizedFileURL.path
                    if let i = self.items.firstIndex(where: { $0.url.standardizedFileURL.path == std }) {
                        self.items[i] = item
                    } else {
                        self.items.append(item)
                    }
                } else {
                    self.log("还原失败：" + self.firstError(out))
                }
                self.busy = false
                self.currentTask = ""
                self.restoreOpen = false
            }
        }
    }

    // ---- 还原面板：选择待还原文件 + 手动指定映射表
    /// 按引擎同样的规则推断映射表：历史记录里的映射表 > 同目录按文件名推断的 _映射.md > 长期表兜底。
    func detectMapPath(for src: URL) -> URL? {
        let fm = FileManager.default
        // 1) 历史记录：优先匹配「替换后文件」，其次匹配原文件，取最新
        if let data = try? Data(contentsOf: Engine.historyURL),
           let hist = (try? JSONSerialization.jsonObject(with: data)) as? [[String: Any]] {
            let target = src.standardizedFileURL.resolvingSymlinksInPath().path
            var outMatch: [String: Any]? = nil
            var srcMatch: [String: Any]? = nil
            for e in hist {
                guard (e["type"] as? String ?? "replace") == "replace" else { continue }
                let outPath = URL(fileURLWithPath: e["output"] as? String ?? "").standardizedFileURL.resolvingSymlinksInPath().path
                let srcPath = URL(fileURLWithPath: e["source"] as? String ?? "").standardizedFileURL.resolvingSymlinksInPath().path
                if outPath == target { outMatch = e }
                else if srcPath == target { srcMatch = e }
            }
            if let m = (outMatch ?? srcMatch)?["map"] as? String, fm.fileExists(atPath: m) {
                return URL(fileURLWithPath: m)
            }
        }
        // 2) 同目录按文件名推断
        var stem = src.deletingPathExtension().lastPathComponent
        for suf in ["_还原", "_已还原"] where stem.hasSuffix(suf) {
            stem = String(stem.dropLast(suf.count))
            break
        }
        let base = stem.replacingOccurrences(of: "_替换后_\\d{6}$", with: "", options: .regularExpression)
            .replacingOccurrences(of: "_替换后$", with: "", options: .regularExpression)
        for b in [base, stem] {
            for suf in ["_映射.md", "_映射表.md"] {
                let p = src.deletingLastPathComponent().appendingPathComponent(b + suf)
                if fm.fileExists(atPath: p.path) { return p }
            }
        }
        // 3) 长期表兜底
        if fm.fileExists(atPath: Engine.longtermURL.path) { return Engine.longtermURL }
        return nil
    }

    /// 打开还原面板：待还原文件 + 可手动指定的映射表
    func openRestorePanel(for src: URL) {
        restoreSrc = src
        restoreAutoMap = detectMapPath(for: src)
        restoreMap = nil          // 默认不指定，由引擎自动定位
        restoreOpen = true
    }

    /// 统计映射表里可用的条目数（未加 # 的行）
    func mapEntryCount(_ url: URL?) -> Int {
        guard let url, let text = try? String(contentsOf: url, encoding: .utf8) else { return 0 }
        var n = 0
        for raw in text.components(separatedBy: .newlines) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") || line.hasPrefix("//") { continue }
            if line.contains("-") { n += 1 }
        }
        return n
    }

    // ---- 长期表
    func longtermCount(_ text: String? = nil) -> Int {
        let s = text ?? (try? String(contentsOf: Engine.longtermURL, encoding: .utf8)) ?? ""
        var n = 0
        for raw in s.components(separatedBy: .newlines) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") || line.hasPrefix("//") { continue }
            if line.contains("-") { n += 1 }
        }
        return n
    }

    /// 打开长期表编辑器（文件不存在时让引擎创建一份带说明的空表）
    func openLongterm() {
        let url = Engine.longtermURL
        if !FileManager.default.fileExists(atPath: url.path) {
            // 让引擎创建一份带格式说明的空表（--path 只打印路径，不创建）
            log(Engine.run(["longterm"]).1)
        }
        longtermText = (try? String(contentsOf: url, encoding: .utf8)) ?? ""
        longtermOpen = true
        log("[长期表] \(url.path)（当前 \(longtermCount(longtermText)) 项；识别时自动沿用，无需重新识别）")
    }

    func saveLongterm() {
        let url = Engine.longtermURL
        do {
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try longtermText.write(to: url, atomically: true, encoding: .utf8)
            longtermOpen = false
            log("[长期表已保存] \(longtermCount(longtermText)) 项：\(url.lastPathComponent)")
        } catch {
            log("[错误] 保存长期表失败：\(error.localizedDescription)")
        }
    }

    /// 把候选清单里已勾选的项写入长期表（同名更新替换名）
    func addCheckedToLongterm() {
        let checked = candidates.filter {
            $0.enabled && !$0.orig.trimmingCharacters(in: .whitespaces).isEmpty
                && !$0.repl.trimmingCharacters(in: .whitespaces).isEmpty
        }
        guard !checked.isEmpty else {
            log("[提示] 没有勾选的候选可写入长期表")
            return
        }
        var argv = ["longterm"]
        for c in checked { argv += ["--add", "\(c.orig)-\(c.repl)"] }
        let (code, out) = Engine.run(argv)
        log(out)
        if code == 0 {
            log("[已写入长期表] \(checked.count) 项，以后识别自动沿用，不用重新识别")
            longtermText = (try? String(contentsOf: Engine.longtermURL, encoding: .utf8)) ?? longtermText
        }
    }

    // ---- 候选清单 / 映射表编辑
    func openMapEditor(_ id: UUID) {
        guard let item = items.first(where: { $0.id == id }) else { return }
        let url = item.mapURL
        let hasMd = FileManager.default.fileExists(atPath: url.path)
        let hasJson = FileManager.default.fileExists(atPath: item.candURL.path)
        guard hasMd || hasJson else {
            log("[提示] 还没有映射表：\(url.path)")
            return
        }
        let text = (try? String(contentsOf: url, encoding: .utf8)) ?? ""
        mapText = text
        editingMapURL = url
        editingItemID = id
        editorDocPath = item.url.path
        if let data = try? Data(contentsOf: item.candURL),
           let rows = try? JSONDecoder().decode([CandidateRow].self, from: data) {
            candidates = rows
        } else {
            candidates = parseMdToCandidates(text)
        }
        newType = "人名"
        newOrig = ""
        newRepl = ""
        editorMode = candidates.isEmpty ? 1 : 0
        editorOpen = true
    }

    func parseMdToCandidates(_ text: String) -> [CandidateRow] {
        var rows: [CandidateRow] = []
        for raw in text.components(separatedBy: .newlines) {
            var line = raw.trimmingCharacters(in: .whitespaces)
            if line.isEmpty { continue }
            var enabled = true
            if line.hasPrefix("# ") {
                enabled = false
                line = String(line.dropFirst(2)).trimmingCharacters(in: .whitespaces)
            } else if line.hasPrefix("#") || line.hasPrefix("//") {
                continue
            }
            // 跳过表头注释/分节注释，避免把说明文字误当成候选行
            if line.hasPrefix("---") || line.contains("出现次数（改中间") || line.hasPrefix("说明：") || line.hasPrefix("每行格式") {
                continue
            }
            guard let dash = line.lastIndex(of: "-") else { continue }
            let left = String(line[..<dash]).trimmingCharacters(in: .whitespaces)
            var right = String(line[line.index(after: dash)...]).trimmingCharacters(in: .whitespaces)
            if right.hasSuffix("次") { right.removeLast() }
            if let n = Int(right) {
                guard let d2 = left.lastIndex(of: "-") else { continue }
                let orig = String(left[..<d2]).trimmingCharacters(in: .whitespaces)
                let repl = String(left[left.index(after: d2)...]).trimmingCharacters(in: .whitespaces)
                if orig.isEmpty || repl.isEmpty { continue }
                rows.append(CandidateRow(enabled: enabled, type: "", orig: orig, repl: repl, count: n, source: ""))
            } else {
                let orig = left
                let repl = right
                if orig.isEmpty || repl.isEmpty { continue }
                rows.append(CandidateRow(enabled: enabled, type: "", orig: orig, repl: repl, count: 0, source: ""))
            }
        }
        return rows
    }

    /// 从文本编辑切回候选清单时，用 md 的文本重建候选行，并尽量保留原来的类型/来源信息
    func applyParsedText(_ parsed: [CandidateRow]) {
        var oldByOrig: [String: CandidateRow] = [:]
        for c in candidates where !c.orig.isEmpty { oldByOrig[c.orig] = c }
        var merged: [CandidateRow] = []
        for var c in parsed {
            if let old = oldByOrig[c.orig], c.type.isEmpty {
                c.type = old.type
                c.source = old.source
            }
            merged.append(c)
        }
        candidates = merged
    }

    func buildMdText() -> String {
        var lines = [kMapHeader]
        for c in candidates {
            let orig = c.orig.trimmingCharacters(in: .whitespaces)
            let repl = c.repl.trimmingCharacters(in: .whitespaces)
            if orig.isEmpty || repl.isEmpty { continue }
            var line = "\(orig)-\(repl)" + (c.count > 0 ? "-\(c.count)" : "")
            if !c.enabled { line = "# " + line }
            lines.append(line)
        }
        return lines.joined(separator: "\n") + "\n"
    }

    private func writeCandidatesJSON() {
        guard let id = editingItemID,
              let item = items.first(where: { $0.id == id }) else { return }
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .withoutEscapingSlashes]
        if let data = try? enc.encode(candidates) {
            try? data.write(to: item.candURL, options: .atomic)
        }
    }

    private func refreshItemAfterSave() {
        guard let id = editingItemID else { return }
        let active = candidates.filter { $0.enabled && !$0.orig.trimmingCharacters(in: .whitespaces).isEmpty && !$0.repl.trimmingCharacters(in: .whitespaces).isEmpty }
        let sum = active.reduce(0) { $0 + $1.count }
        update(id) {
            $0.terms = active.count
            $0.hits = sum
            if $0.status == .ready {
                $0.message = "映射表已更新：\(active.count) 项，共 \(sum) 次（点『候选/映射』可继续核对）"
            }
        }
    }

    /// 清单模式保存：写 md（文本编辑用）+ 候选 json（清单用）
    func saveCandidates() {
        guard let url = editingMapURL else { return }
        do {
            try buildMdText().write(to: url, atomically: true, encoding: .utf8)
        } catch {
            log("[错误] 保存映射表失败：\(error.localizedDescription)")
            return
        }
        writeCandidatesJSON()
        refreshItemAfterSave()
        editorOpen = false
        log("[映射表已保存] \(url.lastPathComponent)（候选清单）")
    }

    /// 文本模式保存：写 md，并同步候选 json（保留可识别的类型/来源）
    func saveMap() {
        guard let url = editingMapURL else { return }
        do {
            try mapText.write(to: url, atomically: true, encoding: .utf8)
        } catch {
            log("[错误] 保存映射表失败：\(error.localizedDescription)")
            return
        }
        let parsed = parseMdToCandidates(mapText)
        applyParsedText(parsed)
        writeCandidatesJSON()
        refreshItemAfterSave()
        editorOpen = false
        log("[映射表已保存] \(url.lastPathComponent)")
    }

    func saveCurrent() {
        if editorMode == 0 { saveCandidates() } else { saveMap() }
    }

    /// 手动添加候选：调用引擎 alias 子命令生成默认化名/掩码并统计出现次数
    func addCandidate() {
        let orig = newOrig.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !orig.isEmpty else { return }
        if candidates.contains(where: { $0.orig == orig }) {
            log("[提示] 候选已存在：\(orig)")
            return
        }
        let typ = newType
        var repl = newRepl.trimmingCharacters(in: .whitespacesAndNewlines)
        var cnt = 0
        let avoid = candidates.map { $0.repl }.joined(separator: ",")
        let (code, out) = Engine.run(["alias", "--type", typ, "--orig", orig, "--avoid", avoid, "--doc", editorDocPath])
        if code == 0, let data = out.data(using: .utf8),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if repl.isEmpty, let r = obj["repl"] as? String { repl = r }
            if let c = obj["count"] as? Int { cnt = c }
        }
        if repl.isEmpty { repl = orig + "****" }
        candidates.append(CandidateRow(enabled: true, type: typ, orig: orig, repl: repl, count: cnt, source: "手动"))
        newOrig = ""
        newRepl = ""
        log("[已添加候选] [\(typ)] \(orig) -> \(repl)（文中出现 \(cnt) 次）")
    }

    func removeCandidate(_ id: UUID) {
        candidates.removeAll { $0.id == id }
    }

    func reveal(_ url: URL?) {
        guard let url = url, FileManager.default.fileExists(atPath: url.path) else { return }
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    func openText(_ url: URL?) {
        guard let url = url, FileManager.default.fileExists(atPath: url.path) else { return }
        NSWorkspace.shared.open(url)
    }
}

let gModel = AppModel()

// MARK: - App 入口

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationWillFinishLaunching(_ notification: Notification) {
        // 始终单窗口，避免再次打开文档时出现标签页栏
        NSWindow.allowsAutomaticWindowTabbing = false
    }
    func application(_ application: NSApplication, open urls: [URL]) {
        DispatchQueue.main.async { gModel.add(urls) }
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}

@main
struct FileHelperApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate

    var body: some Scene {
        Window("文件助手", id: "main") {
            ContentView()
                .environmentObject(gModel)
                .frame(minWidth: 860, minHeight: 620)
        }
        .windowResizability(.contentMinSize)
        .commands {
            CommandGroup(replacing: .newItem) {}
        }
    }
}

// MARK: - 主界面

struct ContentView: View {
    @EnvironmentObject var model: AppModel
    @State private var dropTargeted = false

    var hasAdded: Bool { model.items.contains { $0.status == .added } }
    var hasReady: Bool { model.items.contains { $0.status == .ready } }

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            toolbar
            Divider()
            docList
            Divider()
            logPanel
        }
        .background(Color(nsColor: .windowBackgroundColor))
        .onAppear { model.checkModel() }
        .onDrop(of: [UTType.fileURL], isTargeted: $dropTargeted) { providers in
            handleDrop(providers)
            return true
        }
        .overlay {
            if dropTargeted {
                ZStack {
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .fill(Color.accentColor.opacity(0.08))
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 2, dash: [8, 6]))
                    VStack(spacing: 10) {
                        Image(systemName: "arrow.down.doc.fill").font(.system(size: 42))
                        Text("松开鼠标，把文档加入列表").font(.title3).bold()
                    }
                    .foregroundStyle(Color.accentColor)
                }
                .padding(8)
                .allowsHitTesting(false)
            }
        }
        .sheet(isPresented: $model.editorOpen) { mapEditorSheet }
        .sheet(isPresented: $model.longtermOpen) { longtermSheet }
        .sheet(isPresented: $model.restoreOpen) { restoreSheet }
    }

    // ---- 顶部标题
    var header: some View {
        HStack(alignment: .center, spacing: 12) {
            Image(systemName: "text.badge.xmark")
                .font(.system(size: 26, weight: .semibold))
                .foregroundStyle(Color.accentColor)
            VStack(alignment: .leading, spacing: 2) {
                Text("文件助手").font(.title2).bold()
                Text("长期表固定项 + 规则识别 + 本地 Qwen3-4B 查漏补缺 · 化名默认拼音缩写 · 全程本机")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            HStack(spacing: 6) {
                Circle()
                    .fill(model.modelOK == nil ? Color.gray : (model.modelOK == true ? Color.green : Color.red))
                    .frame(width: 9, height: 9)
                Text(model.modelStatus).font(.caption).foregroundStyle(.secondary)
                Button("重新检查") { model.checkModel() }
                    .buttonStyle(.link)
                    .font(.caption)
            }
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 12)
    }

    // ---- 操作栏
    var toolbar: some View {
        VStack(spacing: 8) {
            HStack(spacing: 10) {
                Button {
                    pickFiles()
                } label: {
                    Label("添加文档", systemImage: "plus.circle.fill")
                }
                .disabled(model.busy)
                Button {
                    model.openLongterm()
                } label: {
                    Label("长期表", systemImage: "pin.circle")
                }
                .disabled(model.busy)
                .help("每次文档都一样的固定替换项：写进长期表后识别时自动沿用，不用重新识别")
                Text("支持 .docx / .txt / .md，可多选或选文件夹；也可以直接把文档拖进窗口")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                Toggle("仅用长期表", isOn: $model.onlyLongterm)
                    .toggleStyle(.checkbox)
                    .font(.callout)
                    .disabled(model.busy)
                    .help("勾选后跳过规则识别与本地模型，只按长期表的固定项生成当次映射表（最快）")
                Stepper(value: $model.samples, in: 4...16) {
                    Text("模型抽样 \(model.samples) 段").font(.callout)
                }
                .help("规则识别始终全量运行；这里控制本地 Qwen3 从全文均匀抽取多少段（每段 1800 字）做查漏补缺，长文档建议 10~12 段")
                .disabled(model.busy)
            }
            HStack(spacing: 10) {
                Button {
                    model.scanAll()
                } label: {
                    Label(model.onlyLongterm ? "① 仅用长期表生成映射" : "① 识别并生成候选",
                          systemImage: model.onlyLongterm ? "pin.circle" : "sparkle.magnifyingglass")
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.busy || !hasAdded)

                Button {
                    model.replaceAll()
                } label: {
                    Label("② 逐个替换", systemImage: "arrow.left.arrow.right")
                }
                .buttonStyle(.borderedProminent)
                .tint(.green)
                .disabled(model.busy || !hasReady)

                Button {
                    pickRestoreFile()
                } label: {
                    Label("还原文件", systemImage: "arrow.uturn.backward.circle")
                }
                .disabled(model.busy)
                .help("随时把替换后的文档按映射表反向还原回原名；可手动指定映射表，重启 App 后也能用")

                Spacer()

                if model.busy {
                    ProgressView().controlSize(.small)
                    Text(model.currentTask).font(.callout).foregroundStyle(.secondary).lineLimit(1)
                } else {
                    Text(summaryText).font(.callout).foregroundStyle(.secondary)
                }

                Button("清空列表") { model.clear() }
                    .disabled(model.busy || model.items.isEmpty)
            }
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 10)
    }

    var summaryText: String {
        let added = model.items.filter { $0.status == .added }.count
        let ready = model.items.filter { $0.status == .ready }.count
        let replaced = model.items.filter { $0.status == .replaced }.count
        let restored = model.items.filter { $0.status == .restored }.count
        if model.items.isEmpty { return "还没有文档" }
        var parts: [String] = []
        if added > 0 { parts.append("待识别 \(added)") }
        if ready > 0 { parts.append("待替换 \(ready)") }
        if replaced > 0 { parts.append("已替换 \(replaced)") }
        if restored > 0 { parts.append("已还原 \(restored)") }
        return parts.joined(separator: " · ")
    }

    // ---- 文档列表
    var docList: some View {
        ZStack {
            if model.items.isEmpty {
                VStack(spacing: 12) {
                    Image(systemName: "doc.on.doc")
                        .font(.system(size: 46))
                        .foregroundStyle(.tertiary)
                    Text("把文档拖到这里，或点左上角「添加文档」")
                        .font(.title3)
                        .foregroundStyle(.secondary)
                    Text("流程：① 长期表固定项自动沿用 + 规则识别（手机/身份证/产权证/住址/公司/人名全量扫描）+ 本地模型查漏补缺 → ② 在候选清单里勾选、改化名或手动添加，也可把常用项写进长期表 → ③ 逐个替换（同时清空作者/公司等元数据）→ ④ 需要时按映射表一键还原（保留你对文件的修改）")
                        .font(.caption)
                        .foregroundStyle(.tertiary)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 40)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    LazyVStack(spacing: 8) {
                        ForEach(model.items) { item in
                            DocRow(item: item)
                        }
                    }
                    .padding(14)
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    // ---- 日志
    var logPanel: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("运行日志").font(.caption).bold().foregroundStyle(.secondary)
                Spacer()
                Button("复制") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(model.logs, forType: .string)
                }
                .buttonStyle(.link)
                .font(.caption)
            }
            .padding(.horizontal, 14)
            .padding(.top, 6)
            .padding(.bottom, 4)

            ScrollViewReader { proxy in
                ScrollView {
                    Text(model.logs.isEmpty ? "（这里会显示本地引擎的运行输出）" : model.logs)
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(model.logs.isEmpty ? .tertiary : .secondary)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 14)
                        .padding(.bottom, 8)
                        .id("log-bottom")
                }
                .frame(height: 132)
                .onChange(of: model.logs) { _ in
                    proxy.scrollTo("log-bottom", anchor: .bottom)
                }
            }
        }
        .background(Color(nsColor: .textBackgroundColor))
    }

    // ---- 候选清单 / 映射表编辑 sheet
    var mapEditorSheet: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Text("候选清单 / 映射表：\(model.editingMapURL?.lastPathComponent ?? "")")
                    .font(.headline)
                Spacer()
                Picker("", selection: $model.editorMode) {
                    Text("候选清单").tag(0)
                    Text("文本编辑").tag(1)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 190)
                .onChange(of: model.editorMode) { mode in
                    if mode == 1 {
                        model.mapText = model.buildMdText()
                    } else {
                        model.applyParsedText(model.parseMdToCandidates(model.mapText))
                    }
                }
            }
            Text("勾选要替换的候选；中间的「替换为」可直接改化名/掩码（默认拼音首字母缩写，缩写相同时加数字：wm、wm1、wm2…）。来源：长期表 = 每次沿用的固定项（不再重新识别）；规则 = 离线规则全量识别；模型 = 本地 Qwen3 查漏补缺；手动 = 你自己添加的。取消勾选 = 不替换。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if model.editorMode == 0 {
                candidateList
            } else {
                TextEditor(text: $model.mapText)
                    .font(.system(size: 13, design: .monospaced))
                    .frame(minWidth: 760, minHeight: 400)
                    .padding(4)
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.35)))
                Text("每行格式：原名-改后名字-出现次数（例：王明-wm-13、王铭-wm1-12、13812345678-138****5678-3）；行首加 # 或删掉某行 = 不替换。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            HStack {
                Text("保存后回到主窗口点「② 逐个替换」生效；原始文档不会被改写。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                Button("取消") { model.editorOpen = false }
                    .keyboardShortcut(.cancelAction)
                Button("保存") { model.saveCurrent() }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(.borderedProminent)
            }
        }
        .padding(18)
        .frame(minWidth: 860, minHeight: 600)
    }

    // ---- 长期表编辑 sheet
    var longtermSheet: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: "pin.circle.fill").foregroundStyle(Color.accentColor)
                Text("长期表").font(.headline)
                Spacer()
                Text("当前 \(model.longtermCount(model.longtermText)) 项").font(.caption).foregroundStyle(.secondary)
            }
            Text("每次文档都一样的固定替换项写在这里，一行一项：原名-替换名（例：王明-wm）。以后识别时自动沿用，无需重新识别；出现次数会按当次文档重新统计。行首加 # 表示停用。也可以在「候选/映射」里勾选后点「写入长期表」。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Text(Engine.longtermURL.path)
                .font(.caption2)
                .foregroundStyle(.tertiary)
                .textSelection(.enabled)
            TextEditor(text: $model.longtermText)
                .font(.system(size: 13, design: .monospaced))
                .frame(minWidth: 720, minHeight: 380)
                .padding(4)
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.35)))
            HStack {
                Button("在访达显示") { model.reveal(Engine.longtermURL) }
                    .buttonStyle(.link)
                Text("勾选主窗口「仅用长期表」可完全跳过识别").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("取消") { model.longtermOpen = false }
                    .keyboardShortcut(.cancelAction)
                Button("保存") { model.saveLongterm() }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(.borderedProminent)
            }
        }
        .padding(18)
        .frame(minWidth: 780, minHeight: 560)
    }

    // ---- 还原面板 sheet
    var restoreSheet: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                Image(systemName: "arrow.uturn.backward.circle.fill").foregroundStyle(Color.accentColor)
                Text("还原文件").font(.headline)
                Spacer()
            }
            Text("按映射表把化名换回原名，保留你对替换后文件的所有修改；生成新的「_还原」文件，原文件不动。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            // 待还原文件
            VStack(alignment: .leading, spacing: 4) {
                Text("待还原文件").font(.callout.weight(.medium))
                HStack(spacing: 8) {
                    Text(model.restoreSrc?.path ?? "—")
                        .font(.system(size: 12, design: .monospaced))
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .textSelection(.enabled)
                    Spacer()
                }
                .padding(8)
                .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .controlBackgroundColor)))
            }

            // 映射表（可手动指定）
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    Text("映射表").font(.callout.weight(.medium))
                    if model.restoreMap == nil {
                        Text("自动定位").font(.caption2).padding(.horizontal, 6).padding(.vertical, 2)
                            .background(Capsule().fill(Color.green.opacity(0.18)))
                            .foregroundStyle(.green)
                    } else {
                        Text("手动指定").font(.caption2).padding(.horizontal, 6).padding(.vertical, 2)
                            .background(Capsule().fill(Color.accentColor.opacity(0.18)))
                            .foregroundStyle(Color.accentColor)
                    }
                    Spacer()
                    if model.restoreMap != nil {
                        Button("改回自动") { model.restoreMap = nil }
                            .controlSize(.small)
                    }
                    Button("选择映射表…") { pickRestoreMap() }
                        .controlSize(.small)
                }
                let effMap = model.restoreMap ?? model.restoreAutoMap
                Text(effMap?.path ?? "未找到映射表（可手动选择一个 .md 映射表）")
                    .font(.system(size: 12, design: .monospaced))
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
                    .padding(8)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .controlBackgroundColor)))
                if let effMap {
                    Text("可还原条目 \(model.mapEntryCount(effMap)) 项" + (model.restoreMap == nil ? "（自动定位；引擎会再校验一次）" : ""))
                        .font(.caption2).foregroundStyle(.secondary)
                } else {
                    Text("引擎的兜底顺序：历史记录 → 同目录 _映射.md → 长期表。")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }

            HStack {
                Text("不指定时按：历史记录 → 同目录 _映射.md → 长期表 依次查找")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("取消") { model.restoreOpen = false }
                    .keyboardShortcut(.cancelAction)
                Button("开始还原") {
                    if let src = model.restoreSrc {
                        model.restoreFile(src, map: model.restoreMap)
                    }
                }
                .keyboardShortcut(.defaultAction)
                .buttonStyle(.borderedProminent)
                .disabled(model.busy || model.restoreSrc == nil)
            }
        }
        .padding(18)
        .frame(minWidth: 640, minHeight: 380)
    }

    var enabledCount: Int {
        model.candidates.filter { $0.enabled && !$0.orig.trimmingCharacters(in: .whitespaces).isEmpty && !$0.repl.trimmingCharacters(in: .whitespaces).isEmpty }.count
    }
    var enabledSum: Int {
        model.candidates.filter { $0.enabled }.reduce(0) { $0 + $1.count }
    }

    var candidateList: some View {
        VStack(spacing: 8) {
            HStack(spacing: 8) {
                Button("全选") { for i in model.candidates.indices { model.candidates[i].enabled = true } }
                    .controlSize(.small)
                Button("全不选") { for i in model.candidates.indices { model.candidates[i].enabled = false } }
                    .controlSize(.small)
                Button("已勾选写入长期表") { model.addCheckedToLongterm() }
                    .controlSize(.small)
                    .help("把已勾选的「原名-替换名」写入长期表，以后识别自动沿用，不用重新识别")
                Text("已启用 \(enabledCount) / \(model.candidates.count) 项，预计替换 \(enabledSum) 处")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
            }
            ScrollView {
                LazyVStack(spacing: 5) {
                    ForEach($model.candidates) { $c in
                        HStack(spacing: 8) {
                            Toggle("", isOn: $c.enabled)
                                .toggleStyle(.checkbox)
                                .labelsHidden()
                            Text(c.type.isEmpty ? "—" : c.type)
                                .font(.caption.weight(.medium))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(Capsule().fill(typeColor(c.type).opacity(0.15)))
                                .foregroundStyle(typeColor(c.type))
                                .frame(width: 52)
                            Text(c.orig)
                                .font(.system(size: 13, design: .monospaced))
                                .textSelection(.enabled)
                                .lineLimit(1)
                                .truncationMode(.middle)
                                .frame(maxWidth: .infinity, alignment: .leading)
                            Image(systemName: "arrow.right")
                                .font(.caption2)
                                .foregroundStyle(.tertiary)
                            TextField("替换为", text: $c.repl)
                                .textFieldStyle(.roundedBorder)
                                .font(.system(size: 13, design: .monospaced))
                                .frame(width: 186)
                            Text("\(c.count) 次")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .frame(width: 46, alignment: .trailing)
                            Text(c.source.isEmpty ? "—" : c.source)
                                .font(.caption2)
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1)
                                .background(Capsule().fill(sourceColor(c.source).opacity(0.14)))
                                .foregroundStyle(sourceColor(c.source))
                                .frame(width: 66)
                            Button {
                                model.removeCandidate(c.id)
                            } label: {
                                Image(systemName: "trash")
                            }
                            .buttonStyle(.borderless)
                            .help("删除该候选")
                        }
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .fill(Color(nsColor: .controlBackgroundColor))
                        )
                    }
                }
            }
            .frame(minHeight: 330)
            Divider()
            HStack(spacing: 8) {
                Image(systemName: "plus.circle").foregroundStyle(.secondary)
                Picker("", selection: $model.newType) {
                    ForEach(kTypeOrder, id: \.self) { Text($0).tag($0) }
                }
                .labelsHidden()
                .frame(width: 86)
                TextField("原名：人名/公司/地址/手机号…", text: $model.newOrig)
                    .textFieldStyle(.roundedBorder)
                    .frame(maxWidth: 250)
                TextField("替换为（留空自动）", text: $model.newRepl)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 160)
                Button("添加") { model.addCandidate() }
                    .disabled(model.newOrig.trimmingCharacters(in: .whitespaces).isEmpty)
                Spacer()
            }
        }
    }

    func typeColor(_ t: String) -> Color {
        switch t {
        case "人名": return .blue
        case "地名": return .teal
        case "公司": return .indigo
        case "住址": return .orange
        case "手机": return .purple
        case "身份证": return .pink
        case "产权证": return .brown
        default: return .gray
        }
    }

    func sourceColor(_ s: String) -> Color {
        if s.contains("长期表") { return .purple }
        if s.contains("规则") { return .green }
        if s.contains("模型") { return .blue }
        if s.contains("手动") { return .orange }
        return .gray
    }

    // ---- 文件选择 / 拖放
    func pickFiles() {
        let panel = NSOpenPanel()
        panel.title = "选择要处理的文档"
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = true
        panel.canChooseFiles = true
        panel.allowsOtherFileTypes = false
        var types: [UTType] = []
        if let t = UTType(filenameExtension: "docx") { types.append(t) }
        if let t = UTType(filenameExtension: "md") { types.append(t) }
        if let t = UTType(filenameExtension: "txt") { types.append(t) }
        types.append(.plainText)
        panel.allowedContentTypes = types
        if panel.runModal() == .OK {
            model.add(panel.urls)
        }
    }

    func pickRestoreFile() {
        let panel = NSOpenPanel()
        panel.title = "选择要还原的文件（替换后的文档）"
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsOtherFileTypes = false
        var types: [UTType] = []
        if let t = UTType(filenameExtension: "docx") { types.append(t) }
        if let t = UTType(filenameExtension: "md") { types.append(t) }
        if let t = UTType(filenameExtension: "txt") { types.append(t) }
        types.append(.plainText)
        panel.allowedContentTypes = types
        if panel.runModal() == .OK, let url = panel.url {
            model.openRestorePanel(for: url)
        }
    }

    /// 手动选择映射表（Markdown）
    func pickRestoreMap() {
        let panel = NSOpenPanel()
        panel.title = "选择映射表（Markdown）"
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsOtherFileTypes = false
        var types: [UTType] = []
        if let t = UTType(filenameExtension: "md") { types.append(t) }
        types.append(.plainText)
        panel.allowedContentTypes = types
        panel.directoryURL = model.restoreSrc?.deletingLastPathComponent()
        if panel.runModal() == .OK, let url = panel.url {
            model.restoreMap = url
        }
    }

    func handleDrop(_ providers: [NSItemProvider]) {
        for p in providers {
            p.loadItem(forTypeIdentifier: UTType.fileURL.identifier, options: nil) { item, _ in
                var url: URL?
                if let d = item as? Data { url = URL(dataRepresentation: d, relativeTo: nil) }
                else if let u = item as? URL { url = u }
                if let u = url {
                    DispatchQueue.main.async { gModel.add([u]) }
                }
            }
        }
    }
}

// MARK: - 文档行

struct DocRow: View {
    @EnvironmentObject var model: AppModel
    let item: DocItem

    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            Group {
                if item.status.isWorking {
                    ProgressView().controlSize(.small).frame(width: 22, height: 22)
                } else {
                    Image(systemName: item.status.icon)
                        .font(.system(size: 18))
                        .foregroundStyle(item.status.color)
                        .frame(width: 22, height: 22)
                }
            }

            VStack(alignment: .leading, spacing: 3) {
                Text(item.url.lastPathComponent)
                    .font(.body.weight(.medium))
                    .lineLimit(1)
                    .truncationMode(.middle)
                Text(item.message.isEmpty ? item.url.deletingLastPathComponent().path : item.message)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
            }

            Spacer(minLength: 8)

            statusBadge

            HStack(spacing: 6) {
                switch item.status {
                case .added:
                    Button("识别") { model.scanOne(item.id) }
                        .disabled(model.busy)
                    Button("移除") { model.remove(item.id) }
                        .disabled(model.busy)
                case .ready:
                    Button("候选/映射") { model.openMapEditor(item.id) }
                    Button("替换") { model.replaceOne(item.id) }
                        .buttonStyle(.borderedProminent)
                        .tint(.green)
                    Button("移除") { model.remove(item.id) }
                        .disabled(model.busy)
                case .replaced:
                    Button("候选/映射") { model.openMapEditor(item.id) }
                    Button("在访达显示") { model.reveal(item.outputURL) }
                    Button("还原") { model.restoreOne(item.id) }
                        .buttonStyle(.borderedProminent)
                        .tint(.blue)
                case .restored:
                    Button("在访达显示") { model.reveal(item.restoredURL) }
                    Button("打开映射表") { model.openText(item.mapURL) }
                case .scanning, .replacing, .restoring:
                    EmptyView()
                }
            }
            .controlSize(.small)
            .disabled(model.busy && !item.status.isWorking)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 9)
        .background(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(Color(nsColor: .controlBackgroundColor))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(Color.secondary.opacity(0.12), lineWidth: 1)
        )
    }

    var statusBadge: some View {
        Text(item.status.label)
            .font(.caption.weight(.medium))
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(Capsule().fill(item.status.color.opacity(0.14)))
            .foregroundStyle(item.status.color)
            .fixedSize()
    }
}
