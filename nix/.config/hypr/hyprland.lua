local configDir = (os.getenv("HOME") or "") .. "/.config/hypr/config/"

for _, mod in ipairs({
    "variables",
    "env",
    "monitors",
    "input",
    "general",
    "decoration",
    "animations",
    "gestures",
    "layout",
    "rules",
    "binds",
    "exec",
}) do
    package.loaded["config." .. mod] = nil
    dofile(configDir .. mod .. ".lua")
end

hl.config({
    misc = {
        force_default_wallpaper = -1,
    },
})

hl.device({
    name = "epic-mouse-v1",
    sensitivity = -0.5,
})
