use tauri::{Manager, Window};

#[tauri::command]
fn set_click_through(window: Window, ignore: bool) -> Result<(), String> {
    window
        .set_ignore_cursor_events(ignore)
        .map_err(|err| format!("Failed to update click-through mode: {err}"))
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .invoke_handler(tauri::generate_handler![set_click_through])
        .setup(|app| {
            if let Some(window) = app.get_webview_window("overlay") {
                // Default mode: transparent click-through so mouse events pass straight to the RPG
                let _ = window.set_always_on_top(true);
                let _ = window.set_ignore_cursor_events(true);
            }
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
