import AppKit
import Foundation
import PDFKit

let arguments = CommandLine.arguments
guard arguments.count >= 4,
      let document = PDFDocument(url: URL(fileURLWithPath: arguments[1])) else {
    fputs("Unable to open PDF or missing page numbers\n", stderr)
    exit(1)
}

for argument in arguments.dropFirst(3) {
    guard let number = Int(argument), number > 0,
          let page = document.page(at: number - 1) else {
        fputs("Invalid PDF page number\n", stderr)
        exit(1)
    }
    let bounds = page.bounds(for: .mediaBox)
    guard bounds.width > 0, bounds.height > 0 else {
        fputs("Invalid PDF page dimensions\n", stderr)
        exit(1)
    }
    let scale = 2600.0 / max(bounds.width, bounds.height)
    let size = NSSize(width: bounds.width * scale, height: bounds.height * scale)
    let image = page.thumbnail(of: size, for: .mediaBox)
    guard let tiff = image.tiffRepresentation,
          let bitmap = NSBitmapImageRep(data: tiff),
          let png = bitmap.representation(using: .png, properties: [:]) else {
        fputs("Unable to render PDF page\n", stderr)
        exit(1)
    }
    let filename = arguments[2] + String(format: "-page-%03d.png", number)
    try png.write(to: URL(fileURLWithPath: filename), options: .atomic)
}
