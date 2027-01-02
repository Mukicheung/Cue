import AppKit
import CoreGraphics
import Foundation

// Minimal standalone renderer for the Cue macOS app icon (1024x1024 PNG).
let args = CommandLine.arguments
guard args.count >= 2 else {
    fputs("usage: render_icon.swift <out.png> [size]\n", stderr)
    exit(1)
}
let outPath = args[1]
let size = args.count >= 3 ? (Int(args[2]) ?? 1024) : 1024
let sz = CGFloat(size)

let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size,
    bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
    colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
)!
rep.size = NSSize(width: size, height: size)
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
let ctx = NSGraphicsContext.current!.cgContext
ctx.clear(CGRect(x: 0, y: 0, width: sz, height: sz))
ctx.setAllowsAntialiasing(true)
ctx.setShouldAntialias(true)

let pad = sz * 0.095
let rect = CGRect(x: pad, y: pad, width: sz - pad * 2, height: sz - pad * 2)
let radius = rect.width * 0.225
let badgePath = CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
let cs = CGColorSpace(name: CGColorSpace.sRGB)!

// Anodized obsidian body
ctx.saveGState()
ctx.addPath(badgePath)
ctx.clip()
let bgColors = [
    CGColor(srgbRed: 0.185, green: 0.192, blue: 0.215, alpha: 1.0),
    CGColor(srgbRed: 0.098, green: 0.102, blue: 0.116, alpha: 1.0),
    CGColor(srgbRed: 0.062, green: 0.065, blue: 0.075, alpha: 1.0),
] as CFArray
let bg = CGGradient(colorsSpace: cs, colors: bgColors, locations: [0.0, 0.55, 1.0])!
ctx.drawLinearGradient(
    bg,
    start: CGPoint(x: rect.midX, y: rect.maxY),
    end: CGPoint(x: rect.midX, y: rect.minY),
    options: []
)

// Top studio sheen
let glowColors = [
    CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 0.10),
    CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 0.0),
] as CFArray
let glow = CGGradient(colorsSpace: cs, colors: glowColors, locations: [0.0, 1.0])!
ctx.drawRadialGradient(
    glow,
    startCenter: CGPoint(x: rect.midX, y: rect.maxY + rect.height * 0.12),
    startRadius: 0,
    endCenter: CGPoint(x: rect.midX, y: rect.maxY + rect.height * 0.12),
    endRadius: rect.width * 0.80,
    options: []
)
ctx.restoreGState()

// Inner machined rim
let rimRect = rect.insetBy(dx: max(1.0, rect.width * 0.006), dy: max(1.0, rect.width * 0.006))
let rimPath = CGPath(
    roundedRect: rimRect,
    cornerWidth: max(1.0, radius - rect.width * 0.006),
    cornerHeight: max(1.0, radius - rect.width * 0.006),
    transform: nil
)
ctx.addPath(rimPath)
ctx.setStrokeColor(CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 0.16))
ctx.setLineWidth(max(1.0, rect.width * 0.005))
ctx.strokePath()

// Cue glyph (64-unit viewBox centered in the badge)
let glyphBox = rect.insetBy(dx: rect.width * 0.20, dy: rect.height * 0.20)
let s = glyphBox.width / 64.0
let ox = glyphBox.minX
let oy = glyphBox.minY
let white = CGColor(srgbRed: 0.98, green: 0.985, blue: 1.0, alpha: 1.0)

ctx.saveGState()
ctx.setShadow(
    offset: CGSize(width: 0, height: -max(1.0, 1.2 * s)),
    blur: max(1.5, 2.6 * s),
    color: CGColor(srgbRed: 0, green: 0, blue: 0, alpha: 0.42)
)
let strokeW = (size <= 48 ? 4.4 : 3.6) * s
ctx.setStrokeColor(white)
ctx.setLineWidth(strokeW)
ctx.setLineCap(.round)
let yTop = oy + (64.0 - 18.0) * s
let yBot = oy + (64.0 - 46.0) * s
let xLeft = ox + 18.0 * s
let xRight = ox + 46.0 * s
ctx.beginPath()
ctx.move(to: CGPoint(x: xLeft, y: yBot))
ctx.addLine(to: CGPoint(x: xLeft, y: yTop))
ctx.move(to: CGPoint(x: xRight, y: yBot))
ctx.addLine(to: CGPoint(x: xRight, y: yTop))
ctx.strokePath()

let pTop = CGPoint(x: ox + 27.6 * s, y: oy + (64.0 - 21.6) * s)
let pMid = CGPoint(x: ox + 41.8 * s, y: oy + (64.0 - 32.0) * s)
let pBot = CGPoint(x: ox + 27.6 * s, y: oy + (64.0 - 42.4) * s)
let cornerR = (size <= 48 ? 1.0 : 1.45) * s
let tri = CGMutablePath()
tri.move(to: CGPoint(x: pTop.x, y: (pTop.y + pBot.y) * 0.5))
tri.addArc(tangent1End: pTop, tangent2End: pMid, radius: cornerR)
tri.addArc(tangent1End: pMid, tangent2End: pBot, radius: cornerR)
tri.addArc(tangent1End: pBot, tangent2End: pTop, radius: cornerR)
tri.closeSubpath()
ctx.setFillColor(white)
ctx.addPath(tri)
ctx.fillPath()
ctx.restoreGState()

NSGraphicsContext.restoreGraphicsState()
let data = rep.representation(using: .png, properties: [:])!
try data.write(to: URL(fileURLWithPath: outPath))
