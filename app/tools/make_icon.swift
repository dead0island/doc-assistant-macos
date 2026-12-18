import AppKit

let size: CGFloat = 1024
let img = NSImage(size: NSSize(width: size, height: size))
img.lockFocus()

let bgRect = NSRect(x: 44, y: 44, width: 936, height: 936)
let bgPath = NSBezierPath(roundedRect: bgRect, xRadius: 208, yRadius: 208)
let grad = NSGradient(colors: [
    NSColor(calibratedRed: 0.15, green: 0.36, blue: 0.95, alpha: 1),
    NSColor(calibratedRed: 0.04, green: 0.70, blue: 0.68, alpha: 1),
])!
grad.draw(in: bgPath, angle: -45)

// 白色卡片
let card = NSBezierPath(roundedRect: NSRect(x: 182, y: 182, width: 660, height: 660), xRadius: 132, yRadius: 132)
NSColor.white.withAlphaComponent(0.97).setFill()
card.fill()

// 主文字：王a
let attr: [NSAttributedString.Key: Any] = [
    .font: NSFont.systemFont(ofSize: 292, weight: .heavy),
    .foregroundColor: NSColor(calibratedRed: 0.10, green: 0.26, blue: 0.72, alpha: 1),
]
let str = NSAttributedString(string: "王a", attributes: attr)
let sz = str.size()
str.draw(at: NSPoint(x: (size - sz.width) / 2, y: (size - sz.height) / 2 + 8))

// 底部三点装饰（本地/保密感的小提示）
let dotColors: [NSColor] = [
    NSColor(calibratedRed: 0.15, green: 0.36, blue: 0.95, alpha: 1),
    NSColor(calibratedRed: 0.04, green: 0.70, blue: 0.68, alpha: 1),
    NSColor(calibratedRed: 0.99, green: 0.62, blue: 0.16, alpha: 1),
]
for (i, c) in dotColors.enumerated() {
    let r: CGFloat = 26
    let x = size / 2 + CGFloat(i - 1) * 86 - r
    let dot = NSBezierPath(ovalIn: NSRect(x: x, y: 318, width: r * 2, height: r * 2))
    c.setFill()
    dot.fill()
}

img.unlockFocus()

guard let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
      let png = rep.representation(using: .png, properties: [:]) else {
    fputs("icon render failed\n", stderr)
    exit(1)
}
let out = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "/tmp/icon_1024.png"
try! png.write(to: URL(fileURLWithPath: out))
print("wrote", out)
