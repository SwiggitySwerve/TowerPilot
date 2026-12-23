"""Google's Android Emulator (Android Studio or the SDK command line): Linux, macOS and Windows."""
from __future__ import annotations

from towerpilot.emulators.base import Emulator


class AndroidEmulator(Emulator):
    """adb lists it by itself (`emulator-5554`). Verified on Linux 2026-12-23 (API 34, 1080x2560): touches in its window
    reach the `virtio_input_multi_touch` devices and `input swipe` does not."""

    id = "android-emulator"
    label = "Android Emulator"

    def owns(self, props: dict[str, str]) -> bool:
        return props.get("ro.hardware") in ("ranchu", "goldfish")
