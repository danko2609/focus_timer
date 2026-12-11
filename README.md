# Focus Timer

A pomodoro timer for the Cardputer Zero, packaged with SPKG.

| Key | Does |
| --- | --- |
| space / enter | start or pause |
| r | reset the current session |
| up / down (or f / x, = / -) | one minute more or less, while paused |
| tab | switch between focus and break |
| esc / ` / backspace | quit |

When a focus session ends it counts as done and the break starts on its own. Lengths are saved to
`$SPKG_DATA_DIR/settings.json` (that is why the app asks for `storage.app`).

The app is one Python 3 file, `src/focus_timer.py`, using only the standard library. It draws to the framebuffer
(`/dev/fb_lcd`) and reads the keyboard from `/dev/input`. On a computer without a framebuffer, render a frame to a PNG:

```sh
FOCUS_TIMER_PREVIEW=frame.png python3 src/focus_timer.py
```

Build a developer-signed package with `spkg build`; check `spkg.json` with `spkg validate`.
