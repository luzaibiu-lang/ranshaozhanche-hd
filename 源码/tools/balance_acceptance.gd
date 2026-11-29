extends SceneTree
## Capture an exported client's HUD and result box from a real local match.

var opts := {}
var app: Node

func _initialize() -> void:
	AudioServer.set_bus_mute(0, true)
	for arg in OS.get_cmdline_user_args():
		if "=" in arg:
			var pair := arg.trim_prefix("--").split("=", true, 1)
			opts[pair[0]] = pair[1]
	OS.set_environment("LOCALAPPDATA", opts.scratch)
	OS.set_environment("BCHD_VAULT_ROOT", str(opts.scratch).path_join("vault"))
	_run.call_deferred()

func until_ready(condition: Callable, description: String, timeout := 35) -> bool:
	var deadline := Time.get_ticks_msec() + timeout * 1000
	while Time.get_ticks_msec() < deadline:
		if condition.call():
			return true
		await create_timer(0.1).timeout
	push_error("Timed out waiting for " + description)
	quit(2)
	return false

func capture(stage: String) -> bool:
	await RenderingServer.frame_post_draw
	if root.get_texture().get_image().save_png(str(opts.output).path_join(stage + ".png")) != OK:
		push_error("Cannot save " + stage)
		quit(3)
		return false
	var marker := FileAccess.open(str(opts.scratch).path_join(stage), FileAccess.WRITE)
	marker.store_line("captured")
	marker.close()
	return true

func _run() -> void:
	var packs := OS.get_executable_path().get_base_dir().path_join("packs")
	for file in DirAccess.get_files_at(packs):
		if file.ends_with(".pck"):
			ProjectSettings.load_resource_pack(packs.path_join(file), false)
	var fixture: Dictionary = JSON.parse_string(FileAccess.get_file_as_string(str(opts.scratch).path_join("session.json")))
	app = load("res://main.gd").new()
	root.add_child(app)
	app.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	if not await until_ready(func(): return app.catalog_ready, "local catalog"):
		return
	app.net.token = str(fixture.token)
	app.channel_accepted = true
	app._accept_state(await app.net.request("/api/state"))
	for expected in [100, 150, 200]:
		var text := "SP %d/200" % expected
		if not await until_ready(func(): return app.scene == "battle" and is_instance_valid(app.battle_detail) and text in app.battle_detail.text, text):
			return
		if not await capture("sp-" + str(expected)):
			return
	if not await until_ready(func(): return is_instance_valid(app.result_layer) and app.result_layer.visible, "settlement", 140):
		return
	var labels: Array = []
	for control in app.result_layer.panel.get_children():
		if control is Label and control.is_visible_in_tree():
			labels.append(control.text)
	if "+3000 G" not in labels or "+1500 G" not in labels:
		push_error("Incorrect settlement reward labels")
		quit(4)
		return
	await create_timer(0.5).timeout
	if not await capture("settlement"):
		return
	if not await until_ready(func(): return FileAccess.file_exists(str(opts.scratch).path_join("done")), "checked settlement"):
		return
	await app._quit()
