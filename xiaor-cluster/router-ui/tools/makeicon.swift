import AppKit

// 画一个 1024×1024 的图标：深色圆角底 + 三个节点连线的图形。
let size = 1024.0
let img = NSImage(size: NSSize(width: size, height: size))
img.lockFocus()

let ctx = NSGraphicsContext.current!.cgContext
let rect = CGRect(x: 0, y: 0, width: size, height: size)
let path = CGPath(roundedRect: rect.insetBy(dx: 44, dy: 44),
                  cornerWidth: 200, cornerHeight: 200, transform: nil)

ctx.addPath(path)
ctx.clip()
let grad = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(),
                      colors: [NSColor(calibratedRed: 0.10, green: 0.11, blue: 0.16, alpha: 1).cgColor,
                               NSColor(calibratedRed: 0.20, green: 0.16, blue: 0.32, alpha: 1).cgColor] as CFArray,
                      locations: [0, 1])!
ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: size), end: CGPoint(x: size, y: 0), options: [])

// 连线
let center = CGPoint(x: size * 0.5, y: size * 0.54)
let leaves = [CGPoint(x: size * 0.26, y: size * 0.24),
              CGPoint(x: size * 0.74, y: size * 0.24),
              CGPoint(x: size * 0.5, y: size * 0.82)]

ctx.setLineWidth(26)
ctx.setLineCap(.round)
ctx.setStrokeColor(NSColor(calibratedRed: 0.55, green: 0.72, blue: 1.0, alpha: 0.85).cgColor)
for l in leaves {
    ctx.move(to: center)
    ctx.addLine(to: l)
}
ctx.strokePath()

// 节点
func dot(_ p: CGPoint, _ r: CGFloat, _ c: NSColor) {
    ctx.setFillColor(c.cgColor)
    ctx.fillEllipse(in: CGRect(x: p.x - r, y: p.y - r, width: r * 2, height: r * 2))
}
for l in leaves { dot(l, 58, NSColor.white) }
dot(center, 84, NSColor(calibratedRed: 0.45, green: 0.62, blue: 1.0, alpha: 1))

img.unlockFocus()

let out = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "icon.png"
let rep = NSBitmapImageRep(data: img.tiffRepresentation!)!
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: out))
print("wrote \(out)")
