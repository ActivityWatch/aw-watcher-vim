aw-watcher-vim
==============

### Installation

This plugin depends on `curl`, so make sure it is installed and available in your
editor's `PATH`. Choose one installation method below, then restart the editor.

#### Native Neovim packages

[Neovim's native packages](https://neovim.io/doc/user/pack/) load plugins in
`pack/*/start` automatically, without a plugin manager. On Linux/macOS:

```sh
mkdir -p "${XDG_DATA_HOME:-$HOME/.local/share}/nvim/site/pack/activitywatch/start"
git clone https://github.com/ActivityWatch/aw-watcher-vim.git \
  "${XDG_DATA_HOME:-$HOME/.local/share}/nvim/site/pack/activitywatch/start/aw-watcher-vim"
```

With the default data directory, this installs to
`~/.local/share/nvim/site/pack/activitywatch/start/aw-watcher-vim`.

#### Native Vim packages

For Vim with [native package support](https://vimhelp.org/repeat.txt.html#packages),
use the same layout under `~/.vim`:

```sh
mkdir -p ~/.vim/pack/activitywatch/start
git clone https://github.com/ActivityWatch/aw-watcher-vim.git \
  ~/.vim/pack/activitywatch/start/aw-watcher-vim
```

#### AstroNvim / lazy.nvim

For an AstroNvim configuration using `lua/plugins`, create
`lua/plugins/activitywatch.lua` in your Neovim configuration directory (normally
`~/.config/nvim`):

```lua
return {
  { "ActivityWatch/aw-watcher-vim", lazy = false },
}
```

Restart Neovim to install the plugin, then restart again after installation.
`lazy = false` loads it during startup so its `VimEnter` autostart runs. For other
lazy.nvim configurations, add the same plugin specification to your existing
plugin list. See [AstroNvim's plugin configuration guide](https://docs.astronvim.com/configuration/customizing_plugins/).

If you customize the globals listed below, set `vim.g.aw_apiurl_host`,
`vim.g.aw_apiurl_port`, etc. in the specification's
[`init` function](https://lazy.folke.io/spec). The plugin reads these settings when
it is sourced, so a `config` function runs too late. This is a Vimscript plugin;
it does not need a Lua `setup()` call or an `opts` table.

#### Pathogen / Vundle

The older `~/.vim/bundle/aw-watcher-vim` or
`~/.config/nvim/bundle/aw-watcher-vim` layout requires a configured plugin manager
such as Pathogen or Vundle. Cloning into `bundle` alone does not load the plugin.

### Usage

The plugin connects to aw-server on editor startup (by default at
`127.0.0.1:5600`).

- `:AWStatus` — show whether the watcher has connected to aw-server.
- `:AWStart` — connect, or retry now instead of at the next automatic try.
- `:AWStop` — stop logging.

An `E492: Not an editor command: AWStart` error means the plugin has not loaded
successfully. Check the installation path or plugin-manager specification, then
restart the editor. `:scriptnames` should include `plugin/activitywatch.vim`.
An existing `:AWStatus` command reporting `running: 0` means logging is stopped
or the connection has not succeeded. Start ActivityWatch, run `:AWStart`, then
check `:AWStatus` again after the request completes.

Open a file and move the cursor or edit it, then check the
`aw-watcher-vim_<hostname>` bucket in ActivityWatch for events. The watcher records
the file path, language (`filetype`), project (editor working directory) and, inside
a git repository, the current branch; it does not change or depend on the terminal
window title.

If aw-server is not running yet or goes away, the watcher says so once and pauses.
While you use the editor it tries again every 30 seconds, and logging resumes when
aw-server answers. `:AWStart` retries at once.

Reading counts: up to three minutes (`g:aw_pulsetime`) between two keys belong to the
open file. Time in another window doesn't count if the editor hears that you left;
if it doesn't, up to three minutes spent elsewhere are added when you come back.
Neovim hears it in most terminals. Vim asks only terminals it knows as xterm: if
`:echo &t_fe` shows nothing, put this in your vimrc:

```vim
let &t_fe = "\<Esc>[?1004h"
let &t_fd = "\<Esc>[?1004l"
```

Inside tmux, both also need `set -g focus-events on` in `~/.tmux.conf`.

### Configuration

The following global variables are available:

| Variable Name      | Description                                    | Default Value |
|--------------------|------------------------------------------------|---------------|
| `g:aw_apiurl_host` | Sets the _host_ of the Api Url                 | `'127.0.0.1'` |
| `g:aw_apiurl_port` | Sets the _port_ of the Api Url                 | `5600`        |
| `g:aw_api_timeout` | Sets the _timeout_ seconds of the Api request  | `2`           |
| `g:aw_retry_interval` | Seconds between tries while aw-server is unreachable | `30` |
| `g:aw_pulsetime`   | Seconds without a key that still count, e.g. while reading | `180` |
| `g:aw_hostname`    | Overides the default hostname                  | `hostname()`  |
| `g:aw_api_key`     | The API key, if aw-server asks for one         | none          |

Set configuration before the plugin loads. Quote the host in your vimrc:

```vim
let g:aw_apiurl_host = '127.0.0.1'
let g:aw_apiurl_port = 5600
let g:aw_api_timeout = 2
```

Vim interprets an unquoted `127.0.0.1` as concatenation and produces `127001`.

If you have set an [API key](https://docs.activitywatch.net/en/latest/security.html#api-authentication)
in the config file of aw-server, the watcher needs the same one:

```vim
let g:aw_api_key = 'your-secret-key-here'
```

If you publish your vimrc, keep the key in a file of its own that only you can
read, and load it from there:

```vim
let g:aw_api_key = readfile(expand('~/.config/aw-api-key'))[0]
```

### Connection troubleshooting

Use `:messages` to inspect a connection failure. The message includes the
requested URL and curl's diagnostic; `000` means no HTTP response was received.
Check that ActivityWatch is running and that the URL uses the configured host
and port. After correcting the configuration, reload the plugin by restarting
the editor. If only the server was stopped, start it: the watcher reconnects by itself.

With the editor in WSL 2 and ActivityWatch on Windows, `127.0.0.1` is by default
the Linux side, where no aw-server runs. On Windows 11 22H2 and later,
[mirrored networking](https://learn.microsoft.com/windows/wsl/networking#mirrored-mode-networking)
makes the Windows one reachable there.

The heartbeat endpoint accepts a JSON **POST** request. Visiting its URL in a
browser or with a plain `curl URL` sends a GET; that does not test heartbeats.
