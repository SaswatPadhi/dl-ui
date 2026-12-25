"""How to go about each of the stand-in hosts (hosts.py), as dl-ui would send it with a link
(browser/README.md, *Recipes*)."""

SCRIPTED = {
    "pages": r"^https?://media\.test/",
    "file": [r"[?&]session_id="],
    "captcha": {"within": 60},
    "steps": [
        {"gone": "File not found"},
        {"limit": r"not less than (?<minutes>\d+) min"},
        {"name": "start", "press": "a.btn-free", "wait": r"var secs = (\d+)"},
        {"name": "answer", "press": "#captchaform button"},
        {"name": "link", "press": "a.download"},
    ],
}
FORMS = {
    "pages": r"^https?://media\.test/",
    "file": [r"/files/\w+/[^/?]+\.rar$"],
    "steps": [
        {"refused": "Premium only"},
        {"limit": r"wait (?:(?<hours>\d+) hours?, )?(?<minutes>\d+) minutes?, (?<seconds>\d+) sec"},
        {"name": "countdown", "wait": r"Wait (\d+) seconds"},
        {"name": "free", "press": "input[name=method_free]"},
        {"name": "create", "press": "#btn_download"},
    ],
}
