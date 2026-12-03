# Chafa

Select `chafa` in bootstrap to install Chafa from apt on the host that holds
the images. `scripts/setup-tools.sh` handles installation. Select `bash` as
well if the host needs the repository's Bash configuration.

From Ghostty, connect to the host over SSH and run `img` in the remote Bash
shell. Pass one or more remote image paths.

```bash
img 'Project screenshot.png'
```

The function sends Kitty graphics to Ghostty. Inside tmux, it enables graphics
passthrough for the current pane, and that setting stays enabled in the pane.
