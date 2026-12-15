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
    require("config." .. mod)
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
