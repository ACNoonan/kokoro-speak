import AppKit
import ApplicationServices

@MainActor
enum TextSelection {
    // Terminals with copy-on-select (Ghostty) put a finished selection on the
    // pasteboard immediately, but TUI apps that redraw constantly (Claude
    // Code) clear the visible selection before our Cmd+C lands. Track when
    // the pasteboard last changed so grab() can fall back to it.
    private static var lastChangeCount = NSPasteboard.general.changeCount
    private static var lastChangeDate: Date?
    private static var watcher: Timer?
    private static let recentWindow: TimeInterval = 20

    static func startWatching() {
        guard watcher == nil else { return }
        watcher = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { _ in
            Task { @MainActor in notePasteboardChanges() }
        }
    }

    private static func notePasteboardChanges() {
        let count = NSPasteboard.general.changeCount
        if count != lastChangeCount {
            lastChangeCount = count
            lastChangeDate = Date()
        }
    }

    /// Try the accessibility API first; fall back to copying via Cmd+C if no
    /// selection is exposed (web views and Electron apps frequently don't).
    /// As a last resort, use the pasteboard if it changed recently — that
    /// catches copy-on-select terminals where the selection is already gone.
    static func grab() -> String? {
        let trusted = AXIsProcessTrusted()
        let frontApp = NSWorkspace.shared.frontmostApplication?.localizedName ?? "?"
        fputs("Yapper: grab — AX trusted=\(trusted), frontmost=\(frontApp)\n", stderr)
        if let text = axSelectedText(), !text.isEmpty {
            fputs("Yapper: AX selection \(text.count) chars\n", stderr)
            return text
        }
        fputs("Yapper: AX returned nothing — trying Cmd+C\n", stderr)
        if let text = clipboardSelectedText(), !text.isEmpty {
            fputs("Yapper: clipboard path returned \(text.count) chars\n", stderr)
            return text
        }
        notePasteboardChanges()
        if let changed = lastChangeDate, Date().timeIntervalSince(changed) < recentWindow,
           let text = NSPasteboard.general.string(forType: .string),
           !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            fputs("Yapper: using pasteboard changed \(Int(Date().timeIntervalSince(changed)))s ago (\(text.count) chars)\n", stderr)
            return text
        }
        fputs("Yapper: no selection and no recent pasteboard change\n", stderr)
        return nil
    }

    private static func axSelectedText() -> String? {
        let system = AXUIElementCreateSystemWide()
        var focused: AnyObject?
        guard AXUIElementCopyAttributeValue(system, kAXFocusedUIElementAttribute as CFString, &focused) == .success,
              let element = focused else { return nil }
        var value: AnyObject?
        let status = AXUIElementCopyAttributeValue(element as! AXUIElement, kAXSelectedTextAttribute as CFString, &value)
        guard status == .success, let s = value as? String else { return nil }
        return s
    }

    private static func clipboardSelectedText() -> String? {
        let pb = NSPasteboard.general
        let previous = pb.string(forType: .string)
        let beforeCount = pb.changeCount
        fputs("Yapper: pasteboard changeCount before Cmd+C = \(beforeCount)\n", stderr)

        synthesizeCmdC()

        let deadline = Date().addingTimeInterval(0.5)
        while pb.changeCount == beforeCount && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.01)
        }

        let afterCount = pb.changeCount
        fputs("Yapper: pasteboard changeCount after wait = \(afterCount)\n", stderr)
        if afterCount == beforeCount {
            return nil
        }

        let copied = pb.string(forType: .string)
        if let previous, copied != previous {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                pb.clearContents()
                pb.setString(previous, forType: .string)
            }
        }
        return copied
    }

    private static func synthesizeCmdC() {
        let src = CGEventSource(stateID: .combinedSessionState)
        let cKey: CGKeyCode = 8 // 'c'
        let down = CGEvent(keyboardEventSource: src, virtualKey: cKey, keyDown: true)
        let up = CGEvent(keyboardEventSource: src, virtualKey: cKey, keyDown: false)
        down?.flags = .maskCommand
        up?.flags = .maskCommand
        down?.post(tap: .cghidEventTap)
        up?.post(tap: .cghidEventTap)
    }
}
