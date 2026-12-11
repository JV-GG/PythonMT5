"""What's new: changelog parsing and the show-once rule."""
from portal_link import CLIENT_VERSION
from whats_new import notes_for, should_show

SAMPLE = """# What's new
intro line
## 1.2.0
- First thing.
- Second thing.

## 1.1.9
- Older thing.
"""

assert notes_for("1.2.0", SAMPLE) == ["First thing.", "Second thing."]
assert notes_for("1.1.9", SAMPLE) == ["Older thing."]
assert notes_for("9.9.9", SAMPLE) == []

assert should_show(None, "1.2.0", has_settings=True)        # updating from <=1.1.9
assert not should_show(None, "1.2.0", has_settings=False)   # brand-new install
assert should_show("1.2.0", "1.2.1", has_settings=True)     # next update
assert not should_show("1.2.0", "1.2.0", has_settings=True) # already seen

# The real changelog must have notes for the version this code reports
assert notes_for(CLIENT_VERSION), f"CHANGELOG.md has no notes for {CLIENT_VERSION}"
print("ok")
