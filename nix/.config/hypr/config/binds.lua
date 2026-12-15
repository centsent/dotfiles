local ok, loadedVars = pcall(require, "config.variables")
local rawVars = (ok and type(loadedVars) == "table") and loadedVars or {}
local vars = {
	terminal = rawVars.terminal or _G.terminal or "alacritty",
	menu = rawVars.menu or _G.menu or "vicinae toggle",
	fileManager = rawVars.fileManager or _G.fileManager or "EDITOR=nvim kitty --class kitty-yazi yazi",
	browser = rawVars.browser or _G.browser or "firefox",
	logout = rawVars.logout or _G.logout or "pkill Hyprland",
	scriptsDir = rawVars.scriptsDir or _G.scriptsDir or "~/.config/hypr/scripts",
	notificationCenter = rawVars.notificationCenter or _G.notificationCenter or "swaync-client -t -sw",
}
local mainMod = "SUPER"

-- Core Actions
hl.bind(mainMod .. " + RETURN", hl.dsp.exec_cmd(vars.terminal))
hl.bind(mainMod .. " + Q", hl.dsp.window.close())
hl.bind(mainMod .. " + D", hl.dsp.focus({ workspace = "previous" }))
hl.bind(mainMod .. " + V", hl.dsp.window.float({ action = "toggle" }))
hl.bind(mainMod .. " + SHIFT + F", hl.dsp.window.fullscreen())
-- hl.bind(mainMod .. " + Tab", hl.dsp.cyclenext())
hl.bind(mainMod .. " + CTRL + SHIFT + B", hl.dsp.exec_cmd("killall -SIGUSR1 waybar"))
hl.bind(mainMod .. " + M", hl.dsp.exec_cmd(vars.notificationCenter))

-- Applications
hl.bind(mainMod .. " + E", hl.dsp.exec_cmd(vars.fileManager))
hl.bind(mainMod .. " + R", hl.dsp.exec_cmd(vars.menu))
hl.bind(mainMod .. " + F", hl.dsp.exec_cmd(vars.browser))
hl.bind(mainMod .. " + L", hl.dsp.exec_cmd("hyprlock"))
hl.bind(mainMod .. " + CTRL + X", hl.dsp.exec_cmd(vars.logout))
hl.bind(mainMod .. " + A", hl.dsp.exec_cmd("ai-hub-toggle"))
hl.bind(mainMod .. " + CTRL + A", hl.dsp.exec_cmd("ai-hub-app"))
hl.bind(mainMod .. " + SHIFT + A", hl.dsp.exec_cmd("flameshot gui"))
hl.bind(mainMod .. " + CTRL + SHIFT + A", hl.dsp.exec_cmd("hyprshot -m region --clipboard-only"))

-- Window Management
hl.bind(mainMod .. " + P", hl.dsp.window.pseudo())
hl.bind(mainMod .. " + J", hl.dsp.layout("togglesplit"))

hl.bind(mainMod .. " + mouse:272", hl.dsp.window.drag(), { mouse = true })
hl.bind(mainMod .. " + mouse:273", hl.dsp.window.resize(), { mouse = true })

-- Scratchpad (Special Workspace)
hl.bind(mainMod .. " + S", hl.dsp.workspace.toggle_special("magic"))
hl.bind(mainMod .. " + SHIFT + S", hl.dsp.window.move({ workspace = "special:magic" }))

-- Workspace Navigation
hl.bind(mainMod .. " + CTRL + H", hl.dsp.focus({ workspace = "-1" }))
hl.bind(mainMod .. " + CTRL + L", hl.dsp.focus({ workspace = "+1" }))

for i = 1, 10 do
	local key = i % 10
	hl.bind(mainMod .. " + " .. key, hl.dsp.focus({ workspace = i }))
	hl.bind(mainMod .. " + SHIFT + " .. key, hl.dsp.window.move({ workspace = i }))
end

-- Window Focus & Swap
hl.bind(mainMod .. " + SHIFT + H", hl.dsp.focus({ direction = "l" }))
hl.bind(mainMod .. " + SHIFT + L", hl.dsp.focus({ direction = "r" }))
hl.bind(mainMod .. " + SHIFT + J", hl.dsp.focus({ direction = "u" }))
hl.bind(mainMod .. " + SHIFT + K", hl.dsp.focus({ direction = "d" }))

hl.bind(mainMod .. " + ALT + H", hl.dsp.window.swap({ direction = "l" }))
hl.bind(mainMod .. " + ALT + L", hl.dsp.window.swap({ direction = "r" }))
hl.bind(mainMod .. " + ALT + J", hl.dsp.window.swap({ direction = "d" }))
hl.bind(mainMod .. " + ALT + K", hl.dsp.window.swap({ direction = "u" }))

-- Mouse Controls
hl.bind(mainMod .. " + mouse_down", hl.dsp.focus({ workspace = "e+1" }))
hl.bind(mainMod .. " + mouse_up", hl.dsp.focus({ workspace = "e-1" }))

-- Media Controls
hl.bind(
	"XF86AudioRaiseVolume",
	hl.dsp.exec_cmd("wpctl set-volume -l 1.5 @DEFAULT_AUDIO_SINK@ 5%+"),
	{ locked = true, repeating = true }
)
hl.bind(
	"XF86AudioLowerVolume",
	hl.dsp.exec_cmd("wpctl set-volume @DEFAULT_AUDIO_SINK@ 5%-"),
	{ locked = true, repeating = true }
)
hl.bind(
	"XF86AudioMute",
	hl.dsp.exec_cmd("wpctl set-mute @DEFAULT_AUDIO_SINK@ toggle"),
	{ locked = true }
)
hl.bind(
	"XF86AudioMicMute",
	hl.dsp.exec_cmd("wpctl set-mute @DEFAULT_AUDIO_SOURCE@ toggle"),
	{ locked = true }
)
hl.bind("XF86AudioPlay", hl.dsp.exec_cmd("playerctl play-pause"), { locked = true })
hl.bind("XF86AudioPause", hl.dsp.exec_cmd("playerctl play-pause"), { locked = true })
hl.bind("XF86AudioNext", hl.dsp.exec_cmd("playerctl next"), { locked = true })
hl.bind("XF86AudioPrev", hl.dsp.exec_cmd("playerctl previous"), { locked = true })

-- System Management
hl.bind(mainMod .. " + SHIFT + R", hl.dsp.exec_cmd(vars.scriptsDir .. "/reload.sh"))

-- Flameshot PrintScreen binding
hl.bind("Print", function()
    local mon = hl.get_active_monitor()
    local n = mon and mon.id or 0
    hl.exec_cmd("flameshot screen --number " .. n .. " --edit")
end)
