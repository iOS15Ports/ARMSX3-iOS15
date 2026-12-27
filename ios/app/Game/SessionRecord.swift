// SPDX-License-Identifier: GPL-2.0-only
// Documents/armsx3/session.json. Finder can see Documents, so it never names a serial, a title, a path or the device.

import Darwin
import Foundation
import GameController

@MainActor final class SessionRecord {
    static let shared = SessionRecord()

    enum PadSource { case touch, controller }

    static let updateSeconds = 5.0

    private var active = false
    private var utcStart = ""
    private var category = ""
    private var source = ""
    private var isISO = false
    private var mode = ""
    private var bootStatus = 0
    private var guestFlips: UInt64 = 0
    private var guestVblanks: UInt64 = 0
    private var fpsWindow = 0.0
    private var padTouchOK = 0
    private var padControllerOK = 0
    private var padFailed = 0
    private var padLastMask: UInt32 = 0
    private var padLastNonzeroMask: UInt32 = 0
    private var padCrossPresses = 0
    // Rising-edge count per pad bit (Rpcs3PadButton raw value), so a dead button is visible per key.
    private var padPresses: [Int] = Array(repeating: 0, count: 17)
    // Three-stage touch diagnostics: surface reached, button claimed, mask sent (pad_touch_ok).
    private var padTouchesBegan = 0
    private var padTouchesHit = 0
    private var padFramesCount = 0
    private var padLastTouchX = -1.0
    private var padLastTouchY = -1.0
    private var padSurfaceW = -1.0
    private var padSurfaceH = -1.0
    private var padSurfaceInteraction = false
    private var padSurfaceFront = false
    private var padSurfaceIndex = -1
    private var padSurfaceSiblings = 0
    private var stopStatus: Int?

    private init() {}

    // Called by the touch pad and the controller poller with each call's status.
    func countPad(source: PadSource, status: Int, mask: UInt32 = 0) {
        guard active else { return }
        if status == 0 {
            if mask & 0x10 != 0 && padLastMask & 0x10 == 0 { padCrossPresses += 1 }
            let risen = mask & ~padLastMask
            for bit in 0..<17 where risen & (1 << UInt32(bit)) != 0 { padPresses[bit] += 1 }
            padLastMask = mask
            if mask != 0 { padLastNonzeroMask = mask }
        }
        if status != 0 {
            padFailed += 1
        } else if source == .touch {
            padTouchOK += 1
        } else {
            padControllerOK += 1
        }
    }

    func countTouchBegan(_ count: Int, at point: CGPoint?) {
        guard active else { return }
        padTouchesBegan += count
        if let point { padLastTouchX = Double(point.x); padLastTouchY = Double(point.y) }
    }

    func noteTouchSurface(frame: CGRect, interaction: Bool, front: Bool, index: Int, siblings: Int) {
        padSurfaceW = Double(frame.width)
        padSurfaceH = Double(frame.height)
        padSurfaceInteraction = interaction
        padSurfaceFront = front
        padSurfaceIndex = index
        padSurfaceSiblings = siblings
    }

    func countTouchHit(_ count: Int, frames: Int) {
        guard active else { return }
        padTouchesHit += count
        padFramesCount = frames
    }

    // Counters reset, and the previous session's record is rotated aside.
    func start(game: Rpcs3GameEntry, bootStatus: Int) async {
        active = true
        utcStart = Self.utcNow()
        category = game.category
        source = game.fromGamesYml ? "yml" : "hdd0"
        isISO = game.isISO
        mode = "jit"
        self.bootStatus = bootStatus
        guestFlips = 0
        guestVblanks = 0
        fpsWindow = 0
        padTouchOK = 0
        padControllerOK = 0
        padFailed = 0
        padLastMask = 0
        padLastNonzeroMask = 0
        padCrossPresses = 0
        padPresses = Array(repeating: 0, count: 17)
        padTouchesBegan = 0
        padTouchesHit = 0
        padFramesCount = 0
        padLastTouchX = -1
        padLastTouchY = -1
        stopStatus = nil
        await sampleFrames()
        write(rotate: true)
    }

    func update() async {
        guard active else { return }
        await sampleFrames(windowed: true)
        write(rotate: false)
    }

    func finish(stopStatus: Int) async {
        guard active else { return }
        await sampleFrames()
        self.stopStatus = stopStatus
        write(rotate: false)
        active = false
    }

    // Only the 5 s ticks recompute fps_window; the boot and stop samples leave it as it was.
    private func sampleFrames(windowed: Bool = false) async {
        let (vblanks, flips, status) = await withCheckedContinuation { continuation in
            Rpcs3Bridge.frameCounters { vblanks, flips, status in continuation.resume(returning: (vblanks, flips, status)) }
        }
        // A stopped core reads zero counters, which are not a frame sample.
        guard status == 0, vblanks != 0 || flips != 0 else { return }
        if windowed {
            let delta = flips >= guestFlips ? flips - guestFlips : 0
            fpsWindow = (Double(delta) / Self.updateSeconds * 10).rounded() / 10
        }
        guestFlips = flips
        guestVblanks = vblanks
    }

    private func fields() -> [String: Any] {
        let metrics = Rpcs3Bridge.frameMetrics()
        #if DEBUG
        let configuration = "debug"
        #else
        let configuration = "release"
        #endif
        return [
            "schema": "armsx3-session-record/1",
            "utc_start": utcStart,
            "utc_last": Self.utcNow(),
            "configuration": configuration,
            "category": category,
            "source": source,
            "is_iso": isISO,
            "mode": mode,
            "boot_status": bootStatus,
            "guest_flips": guestFlips,
            "guest_vblanks": guestVblanks,
            "fps_window": fpsWindow,
            "points_w": metrics.pointsWidth,
            "points_h": metrics.pointsHeight,
            "scale": metrics.scale,
            "pixel_w": metrics.pixelWidth,
            "pixel_h": metrics.pixelHeight,
            "pad_touch_ok": padTouchOK,
            "pad_controller_ok": padControllerOK,
            "pad_failed": padFailed,
            "pad_last_mask": padLastMask,
            "pad_last_nonzero_mask": padLastNonzeroMask,
            "pad_cross_presses": padCrossPresses,
            "pad_presses_by_bit": padPresses,
            "pad_touches_began": padTouchesBegan,
            "pad_touches_hit": padTouchesHit,
            "pad_frames_count": padFramesCount,
            "pad_last_touch_x": padLastTouchX,
            "pad_last_touch_y": padLastTouchY,
            "pad_diag_v": 3,
            "app_version": Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "",
            "pad_surface_w": padSurfaceW,
            "pad_surface_h": padSurfaceH,
            "pad_surface_interaction": padSurfaceInteraction,
            "pad_surface_front": padSurfaceFront,
            "pad_surface_index": padSurfaceIndex,
            "pad_surface_siblings": padSurfaceSiblings,
            "controller_connected": !GCController.controllers().isEmpty,
            "audio_session_active": Rpcs3Bridge.audioSessionActive(),
            "stop_status": stopStatus.map { $0 as Any } ?? NSNull(),
        ]
    }

    private func write(rotate: Bool) {
        guard let documents = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first else {
            return
        }
        let dir = documents.appendingPathComponent("armsx3", isDirectory: true)
        let current = dir.appendingPathComponent("session.json").path
        let partial = dir.appendingPathComponent("session.json.partial").path
        let previous = dir.appendingPathComponent("session-previous.json").path
        do {
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            let data = try JSONSerialization.data(withJSONObject: fields(), options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
            try data.write(to: URL(fileURLWithPath: partial))
        } catch {
            unlink(partial)
            return
        }
        if rotate { _ = rename(current, previous) }
        if rename(partial, current) != 0 {
            unlink(partial)
        }
    }

    private static func utcNow() -> String {
        ISO8601DateFormatter().string(from: Date())
    }
}
