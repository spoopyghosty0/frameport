"""FrameBridge offers XR_KHR_android_thread_settings, which the Frame's runtime lacks.

YouTube VR aborts in its session setup ("Extension XR_KHR_android_thread_settings is not supported") when the
extension is missing. FrameBridge lists it, accepts it at xrCreateInstance without passing it on, and answers
xrSetAndroidApplicationThreadKHR with success without changing thread scheduling."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / "native/adapter/frame_adapter.c").read_text(encoding="utf-8")


def test_listed_when_the_runtime_lacks_it():
    assert re.search(r'if \(!strcmp\(all\[i\]\.extensionName, "XR_KHR_android_thread_settings"\)\) has_thread_settings = 1;',
                     SRC)
    assert re.search(r'if \(!has_thread_settings\) \{\s*XrExtensionProperties fake = \{XR_TYPE_EXTENSION_PROPERTIES, NULL, '
                     r'"XR_KHR_android_thread_settings",\s*6\};', SRC)


def test_accepted_at_create_and_not_passed_on():
    block = re.search(r'\} else if \(!strcmp\(ext, "XR_KHR_android_thread_settings"\)\) \{(.*?)\}', SRC, re.S)
    assert block and "emulate_thread_settings = 1;" in block.group(1)
    assert "names[kept++]" not in block.group(1)


def test_the_stub_answers_success_only_when_the_app_enabled_it():
    assert re.search(r'if \(emulate_thread_settings && !strcmp\(name, "xrSetAndroidApplicationThreadKHR"\)\) \{\s*'
                     r'\*function = \(PFN_xrVoidFunction\)emu_set_thread;\s*return XR_SUCCESS;', SRC)
    stub = re.search(r"emu_set_thread\(XrSession session, int32_t type, uint32_t tid\) \{(.*?)\n\}", SRC, re.S)
    assert stub and "return XR_SUCCESS;" in stub.group(1)
