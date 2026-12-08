# Record with: vhs docs/demo.tape
# Requires VHS (https://github.com/charmbracelet/vhs) and ffmpeg.
# Output is ignored by git; keep the GIF local or publish it separately.

Output docs/demo.gif
Set FontSize 15
Set Width 1400
Set Height 900
Set Padding 16
Set Margin 12
Set MarginFill "#0b0f14"
Set BorderRadius 8
Set WindowBar Colorful
Set WindowBarSize 38
Set TypingSpeed 60ms

Hide
Type "uv run agent-pulse --demo --speed 2"
Enter
Show

# Let the synthetic session finish streaming all four turns.
Sleep 13s

# Turn diff for the turn that changed src/auth/session.py.
Type "h"
Sleep 400ms
Type "d"
Sleep 3s
Type "Escape"
Sleep 800ms

# Safe Rollback explains that demo sessions cannot touch disk.
Type "r"
Sleep 3s
Type "Escape"
Sleep 800ms

# Switch to the idle session and back.
Type "j"
Sleep 2s
Type "k"
Sleep 1s

# Quit the app.
Type "q"
Sleep 1s
