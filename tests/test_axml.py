from frameport.apk import axml


def test_missing_application_label_uses_activity_resource():
    from conftest import build_axml

    manifest = build_axml([
        ("start", "manifest", [("package", "str", "org.example.game")]),
        ("start", "application", [("debuggable", "bool", False)]),
        ("start", "activity", [("name", "str", "Main"), ("label", "ref", 0x7F020000)]),
        ("end", "activity"), ("end", "application"), ("end", "manifest"),
    ])
    fixed = axml.copy_activity_label_to_application(manifest)
    x = axml.Axml(fixed)
    app = next(el for el in x.elements() if el.name == "application")
    label = next(a for a in app.attrs if x.string(a.name) == "label")
    assert label.dtype == axml.TYPE_REFERENCE and label.value == 0x7F020000
    assert len(fixed) == len(manifest) + 20 and x.get_bool("application", "debuggable") is False
    original = axml.Axml(manifest)
    activity = next(el for el in original.elements() if el.name == "activity")
    new_activity = next(el for el in x.elements() if el.name == "activity")
    assert manifest[activity.offset:activity.offset + activity.size] == fixed[
        new_activity.offset:new_activity.offset + new_activity.size]
    assert axml.copy_activity_label_to_application(fixed) is None


def test_application_label_is_never_replaced():
    from conftest import build_axml

    for kind, value in [("str", "Original"), ("ref", 0x7F020001)]:
        manifest = build_axml([
            ("start", "manifest", []), ("start", "application", [("label", kind, value)]),
            ("start", "activity", [("label", "str", "Other")]), ("end", "activity"),
            ("end", "application"), ("end", "manifest"),
        ])
        assert axml.copy_activity_label_to_application(manifest) is None
    assert axml.copy_activity_label_to_application(build_axml([
        ("start", "manifest", []), ("start", "application", []), ("end", "application"),
        ("end", "manifest"),
    ])) is None


def test_copied_label_preserves_resource_order_and_special_attribute_indices():
    import struct

    from conftest import build_axml

    manifest = build_axml([
        ("start", "manifest", []),
        ("start", "application", [("theme", "ref", 0x0103000A), ("debuggable", "bool", False)]),
        ("start", "activity", [("label", "str", "Game")]), ("end", "activity"),
        ("end", "application"), ("end", "manifest"),
    ])
    x = axml.Axml(manifest)
    ids = [0] * x.count
    for name, resource in [("theme", 0x01010000), ("label", 0x01010001), ("debuggable", 0x0101000F)]:
        ids[x.index(name)] = resource
    resource_map = struct.pack("<HHI", 0x0180, 8, 8 + len(ids) * 4) + struct.pack(f"<{len(ids)}I", *ids)
    pos = x.pool_off + x.pool_size
    data = bytearray(manifest[:pos] + resource_map + manifest[pos:])
    struct.pack_into("<I", data, 4, len(data))
    x = axml.Axml(data)
    app = next(el for el in x.elements() if el.name == "application")
    # All three special indices point at the second attribute, which the insertion moves to third.
    ext = app.offset + 16
    struct.pack_into("<HHH", data, ext + 14, 2, 2, 2)
    fixed = axml.copy_activity_label_to_application(bytes(data))
    x = axml.Axml(fixed)
    app = next(el for el in x.elements() if el.name == "application")
    assert [x.string(a.name) for a in app.attrs] == ["theme", "label", "debuggable"]
    assert struct.unpack_from("<HHH", fixed, app.offset + 16 + 14) == (3, 3, 3)


def test_parse(quest_manifest):
    x = axml.Axml(quest_manifest)
    names = [e.name for e in x.elements()]
    assert names[:3] == ["manifest", "uses-permission", "uses-permission"]
    assert axml.categories(quest_manifest) == {axml.INFO}
    assert x.get_bool("application", "debuggable") is True


def test_fix_launcher(quest_manifest):
    fixed = axml.fix_launcher(quest_manifest)
    assert fixed and axml.categories(fixed) == {axml.LAUNCHER}
    # idempotent: a manifest that already has LAUNCHER is left alone
    assert axml.fix_launcher(fixed) is None
    # everything outside the string pool and the retargeted attribute is untouched
    assert len(fixed) > len(quest_manifest)


def test_fix_launcher_with_a_stray_launcher_category():
    """GitHub #545 (Ultrawings): MAIN+INFO on the game's activity, LAUNCHER without MAIN only on Google VR's
    TransitionVRActivity: Lepton found no MAIN+LAUNCHER activity ("APP_ACTIVITY is empty")."""
    from conftest import build_axml

    def activity(name, action, cats):
        out = [("start", "activity", [("name", "str", name)]), ("start", "intent-filter", [])]
        if action:
            out += [("start", "action", [("name", "str", axml.MAIN)]), ("end", "action")]
        for c in cats:
            out += [("start", "category", [("name", "str", c)]), ("end", "category")]
        return out + [("end", "intent-filter"), ("end", "activity")]
    m = build_axml([("start", "manifest", [("package", "str", "com.x.wings")]), ("start", "application", []),
                    *activity("com.unity3d.player.UnityPlayerActivity", True, [axml.INFO]),
                    *activity("com.google.vr.TransitionVRActivity", False, [axml.LAUNCHER]),
                    ("end", "application"), ("end", "manifest")])
    assert not axml.main_launcher(m)
    fixed = axml.fix_launcher(m)
    assert fixed and axml.main_launcher(fixed, ("activity",))
    assert axml.fix_launcher(fixed) is None
    assert len(fixed) == len(m)  # the existing LAUNCHER string is reused
    # analysis: the stray LAUNCHER doesn't hide the INFO-only start activity
    cats = axml.categories(m)
    assert axml.INFO in cats and axml.LAUNCHER in cats


def test_nodebug(quest_manifest):
    fixed = axml.set_bool_attr(quest_manifest, "application", "debuggable", False)
    assert axml.Axml(fixed).get_bool("application", "debuggable") is False
    assert len(fixed) == len(quest_manifest)


def test_meta_permissions(quest_manifest):
    assert axml.undeclared_meta_permissions(quest_manifest) == ["com.oculus.permission.USE_SCENE"]
    fixed, added = axml.define_meta_permissions(quest_manifest)
    assert added == ["com.oculus.permission.USE_SCENE"]
    used, declared = axml.used_and_declared_permissions(fixed)
    assert "com.oculus.permission.USE_SCENE" in declared
    assert axml.define_meta_permissions(fixed) is None


def test_edits_compose(quest_manifest):
    m = axml.fix_launcher(quest_manifest)
    m = axml.set_bool_attr(m, "application", "debuggable", False)
    m, _ = axml.define_meta_permissions(m)
    assert axml.categories(m) == {axml.LAUNCHER}
    assert axml.Axml(m).get_bool("application", "debuggable") is False


def _two_activity_manifest():
    """WiiCompiled's shape: a 2D LauncherActivity (MAIN+LAUNCHER) and a QuestActivity (MAIN+VR+DEFAULT)."""
    from conftest import build_axml

    def activity(name, cats):
        out = [("start", "activity", [("name", "str", name)]), ("start", "intent-filter", []),
               ("start", "action", [("name", "str", "android.intent.action.MAIN")]), ("end", "action")]
        for c in cats:
            out += [("start", "category", [("name", "str", c)]), ("end", "category")]
        return out + [("end", "intent-filter"), ("end", "activity")]
    return build_axml([("start", "manifest", [("package", "str", "org.x.game")]), ("start", "application", []),
                       *activity("org.x.game.launcher.LauncherActivity", [axml.LAUNCHER]),
                       *activity("org.x.game.QuestActivity", [axml.VR_CATEGORY, axml.DEFAULT]),
                       ("end", "application"), ("end", "manifest")])


def _filters(manifest):
    x = axml.Axml(manifest)
    names = x.strings()
    return {n.rsplit(".", 1)[-1]: sorted(names[i] for k, _, i in items if k == "category")
            for _, n, items in axml.component_filters(manifest)}


def test_a_single_vr_activity_is_not_a_separate_vr_part():
    """GitHub #476: Quest store builds give their only activity MAIN + INFO + VR (no LAUNCHER); that activity is
    the game itself, not a VR part behind a flat launcher."""
    from conftest import build_axml

    def manifest(*cats):
        categories = [e for c in cats for e in (("start", "category", [("name", "str", c)]), ("end", "category"))]
        return build_axml([("start", "manifest", [("package", "str", "org.x.game")]), ("start", "application", []),
                           ("start", "activity", [("name", "str", "com.unity3d.player.UnityPlayerActivity")]),
                           ("start", "intent-filter", []),
                           ("start", "action", [("name", "str", axml.MAIN)]), ("end", "action"),
                           *categories,
                           ("end", "intent-filter"), ("end", "activity"), ("end", "application"), ("end", "manifest")])
    assert axml.vr_activity(manifest(axml.INFO, axml.VR_CATEGORY)) is None
    assert axml.vr_activity(manifest(axml.VR_CATEGORY)) is None
    assert axml.vr_activity(manifest(axml.LAUNCHER, axml.VR_CATEGORY)) is None


def test_start_activity_moves_launcher_to_the_vr_activity():
    m = _two_activity_manifest()
    assert axml.vr_activity(m) == "org.x.game.QuestActivity"
    fixed = axml.set_start_activity(m, "QuestActivity")
    assert _filters(fixed) == {"LauncherActivity": [axml.INFO],
                               "QuestActivity": sorted([axml.LAUNCHER, axml.DEFAULT])}
    assert axml.vr_activity(fixed) is None  # the VR activity is the launcher now
    assert axml.set_start_activity(fixed, "QuestActivity") is None  # nothing left to do
    assert axml.set_start_activity(m, "NoSuchActivity") is None
    # only those two attribute values changed: the rest parses as before
    assert axml.Axml(fixed).attr_str(next(e for e in axml.Axml(fixed).elements() if e.name == "manifest"),
                                     "package") == "org.x.game"


def _sdk_manifest(min_sdk):
    from conftest import build_axml

    return build_axml([
        ("start", "manifest", [("package", "str", "org.x.app")]),
        ("start", "uses-sdk", [("minSdkVersion", "int", min_sdk), ("targetSdkVersion", "int", 34)]),
        ("end", "uses-sdk"),
        ("end", "manifest"),
    ])


def test_min_sdk(quest_manifest):
    assert axml.min_sdk(_sdk_manifest(34)) == 34
    assert axml.min_sdk(_sdk_manifest(29)) == 29
    assert axml.min_sdk(quest_manifest) is None  # no uses-sdk element


def _twa_manifest(value_kind, value):
    from conftest import build_axml

    return build_axml([
        ("start", "manifest", [("package", "str", "dev.pages.mahjong_vr.twa")]),
        ("start", "uses-sdk", [("minSdkVersion", "int", 23)]),
        ("end", "uses-sdk"),
        ("start", "application", []),
        ("start", "meta-data", [("name", "str", "asset_statements"), ("resource", "ref", 0x7F0F0001)]),
        ("end", "meta-data"),
        ("start", "activity", [("name", "str", "com.google.androidbrowserhelper.trusted.LauncherActivity")]),
        ("start", "meta-data", [("name", "str", "android.support.customtabs.trusted.DEFAULT_URL"),
                                ("value", value_kind, value)]),
        ("end", "meta-data"),
        ("start", "meta-data", [("name", "str", "com.example.flag"), ("value", "bool", True)]),
        ("end", "meta-data"),
        ("end", "activity"),
        ("end", "application"),
        ("end", "manifest"),
    ])


def test_meta_data_and_web_wrapper(tmp_path):
    import zipfile

    from frameport.analysis.detect import analyze, web_wrapper

    m = _twa_manifest("str", "https://mahjong-vr.pages.dev/")
    meta = axml.meta_data(m)
    assert meta == {"asset_statements": 0x7F0F0001, "android.support.customtabs.trusted.DEFAULT_URL":
                    "https://mahjong-vr.pages.dev/", "com.example.flag": True}
    assert web_wrapper(meta, axml.Axml(m).strings()) == {"url": "https://mahjong-vr.pages.dev/"}
    # @string/launchUrl (Bubblewrap) without a resource table: still a wrapper, URL unknown
    ref = _twa_manifest("ref", 0x7F0F0002)
    assert web_wrapper(axml.meta_data(ref), axml.Axml(ref).strings()) == {"url": None}
    assert web_wrapper({}, ["com.example.Main"]) is None
    apk = tmp_path / "twa.apk"
    with zipfile.ZipFile(apk, "w") as z:
        z.writestr("AndroidManifest.xml", m)
    a = analyze(apk)
    assert a.extra["web_wrapper"] == {"url": "https://mahjong-vr.pages.dev/"} and a.extra["min_sdk"] == 23


def test_launcher_moves_from_an_alias_to_its_activity():
    """GitHub #400: Flycast's only launcher is <activity-alias MainActivity -> NativeGLActivity>; Lepton only starts
    activities ("APP_ACTIVITY is empty")."""
    from conftest import build_axml

    def flt(action, cats):
        out = [("start", "intent-filter", []), ("start", "action", [("name", "str", action)]), ("end", "action")]
        for c in cats:
            out += [("start", "category", [("name", "str", c)]), ("end", "category")]
        return out + [("end", "intent-filter")]
    m = build_axml([("start", "manifest", [("package", "str", "com.flycast.emulator.vr")]),
                    ("start", "application", []),
                    ("start", "activity", [("name", "str", "com.flycast.emulator.VrSetupActivity")]),
                    *flt(axml.MAIN, [axml.DEFAULT]), ("end", "activity"),
                    ("start", "activity", [("name", "str", "com.flycast.emulator.NativeGLActivity")]),
                    ("end", "activity"),
                    ("start", "activity-alias", [("name", "str", "com.flycast.emulator.MainActivity"),
                                                 ("targetActivity", "str", "com.flycast.emulator.NativeGLActivity")]),
                    *flt(axml.MAIN, [axml.LAUNCHER, axml.VR_CATEGORY]),
                    *flt("android.intent.action.VIEW", [axml.DEFAULT]), ("end", "activity-alias"),
                    ("end", "application"), ("end", "manifest")])
    assert not axml.launcher_on_activity(m)
    fixed = axml.launcher_from_alias(m)
    assert axml.launcher_on_activity(fixed)
    assert _filters(fixed) == {"VrSetupActivity": [axml.DEFAULT],
                               "NativeGLActivity": sorted([axml.LAUNCHER, axml.VR_CATEGORY]),
                               "MainActivity": sorted([axml.INFO, axml.VR_CATEGORY, axml.DEFAULT])}
    assert axml.launcher_from_alias(fixed) is None
    x = axml.Axml(fixed)
    assert x.attr_str(next(e for e in x.elements() if e.name == "manifest"), "package") == "com.flycast.emulator.vr"
    assert [e.name for e in x.elements()][6:10] == ["activity", "intent-filter", "action", "category"]
