"""
patch_closing.py - adds the spoken sign-off to the end of every new blend.

Run it from the podblendz-backend folder:

    python patch_closing.py

It backs up generate_blend.py first (generate_blend.py.before-closing), makes one
change, checks the result still compiles, and puts the backup back if it does not.
Running it twice does nothing the second time.
"""
import py_compile
import re
import shutil
import sys

PATH = "generate_blend.py"
BACKUP = "generate_blend.py.before-closing"

LINE = ("Liked what you heard? Go deeper: the full episodes, when available, are linked below. "
        "This was PodBlendz, where podcast knowledge comes together.")

CONSTANT = (
    '# Spoken at the end of every blend, after the closing takeaway.  Same words every time.\n'
    'CLOSING_LINE = (\n'
    '    "' + LINE + '"\n'
    ')\n'
    '\n'
    '\n'
)

TAIL_NEW = (
    '    flush()\n'
    '\n'
    '    # Sign-off: points listeners to the full episodes, then the tagline\n'
    '    closing_audio = generate_tts(CLOSING_LINE, media_path("closing"))\n'
    '    if closing_audio:\n'
    '        add_silence(600)\n'
    '        add_audio(closing_audio)\n'
    '    else:\n'
    '        log.warning("The closing line could not be recorded, so this blend ends without a sign-off.")\n'
    '    return clips, state["speaker_clips"]\n'
)


def main():
    try:
        with open(PATH, encoding="utf-8", newline="") as f:
            text = f.read()
    except FileNotFoundError:
        print(f"{PATH} not found. Run this from the podblendz-backend folder.")
        return 1

    if "CLOSING_LINE" in text:
        print("Already patched. Nothing to do.")
        return 0

    nl = "\r\n" if "\r\n" in text else "\n"
    work = text.replace("\r\n", "\n")

    head = "def build_timeline(blend, query, dedupe=False):"
    tail = re.compile(r'    flush\(\)\n    return clips, state\["speaker_clips"\]\n')
    if work.count(head) != 1 or len(tail.findall(work)) != 1:
        print("Could not find the exact spot to change, so nothing was changed.")
        print("Send me the output of:  Select-String -Path generate_blend.py -Pattern 'def build_timeline','return clips'")
        return 2

    work = work.replace(head, CONSTANT + head)
    work = tail.sub(lambda m: TAIL_NEW, work)

    shutil.copyfile(PATH, BACKUP)
    with open(PATH, "w", encoding="utf-8", newline="") as f:
        f.write(work.replace("\n", nl))

    try:
        py_compile.compile(PATH, doraise=True)
    except py_compile.PyCompileError as exc:
        shutil.copyfile(BACKUP, PATH)
        print(f"The change did not compile ({exc.msg}). The original file was put back.")
        return 3

    print("Done. New blends will end with the sign-off. Backup: " + BACKUP)
    return 0


if __name__ == "__main__":
    sys.exit(main())
