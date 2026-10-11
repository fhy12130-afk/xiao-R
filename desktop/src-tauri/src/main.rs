#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::Duration;

use tauri::{AppHandle, Manager, RunEvent};

struct CoreChild(Mutex<Option<Child>>);

const DEFAULT_CORE_PORT: u16 = 8765;

/// A TCP listener is not enough: another local service could happen to occupy
/// the port. Only reuse a listener that speaks the ABS health contract.
fn core_is_healthy(port: u16) -> bool {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&address, Duration::from_millis(250)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(400)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(250)));
    let token = std::env::var("ABS_API_TOKEN").ok();
    let request = match token.as_deref() {
        Some(token) if !token.contains('\r') && !token.contains('\n') => format!(
            "GET /api/v1/health HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n\r\n"
        ),
        Some(_) => return false,
        None => "GET /api/v1/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".to_string(),
    };
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut response = Vec::with_capacity(1024);
    let mut chunk = [0_u8; 1024];
    while response.len() < 16 * 1024 {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => response.extend_from_slice(&chunk[..read]),
            Err(_) => break,
        }
    }
    let response = String::from_utf8_lossy(&response);
    let Some((status, body)) = response.split_once("\r\n\r\n") else {
        return false;
    };
    status.starts_with("HTTP/1.1 200 ")
        && body.contains("\"ok\":true")
        && body.contains("\"status\":\"ok\"")
}

fn configured_port() -> u16 {
    std::env::var("ABS_CORE_PORT")
        .ok()
        .and_then(|value| value.parse().ok())
        .filter(|port: &u16| *port > 0)
        .unwrap_or(DEFAULT_CORE_PORT)
}

fn bundled_core(app: &AppHandle) -> Option<PathBuf> {
    let resource_dir = app.path().resource_dir().ok()?;
    let candidates = [
        resource_dir.join("binaries/abs-core"),
        resource_dir.join("abs-core"),
        resource_dir.join("binaries/abs-core.exe"),
        resource_dir.join("abs-core.exe"),
    ];
    if let Some(path) = candidates.into_iter().find(|path| path.is_file()) {
        return Some(path);
    }
    // Tauri's externalBin names are suffixed with the target triple in a
    // release bundle (for example `abs-core-x86_64-pc-windows-msvc`).
    std::fs::read_dir(resource_dir.join("binaries"))
        .ok()?
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .find(|path| {
            path.is_file()
                && path
                    .file_name()
                    .and_then(|name| name.to_str())
                    .map(|name| name.starts_with("abs-core-"))
                    .unwrap_or(false)
        })
}

fn start_core_if_needed(app: &AppHandle) -> Option<Child> {
    let port = configured_port();
    if core_is_healthy(port) {
        return None;
    }

    // A release bundle contains a PyInstaller sidecar.  Development keeps the
    // Python fallback so `tauri dev` still works from a source checkout.
    let (mut command, working_dir, bundled): (Command, Option<PathBuf>, bool) = if let Ok(binary) = std::env::var("ABS_CORE_BINARY") {
        (Command::new(binary), None, true)
    } else if let Some(binary) = bundled_core(app) {
        (Command::new(binary), None, true)
    } else {
        let repo = std::env::var("ABS_REPO_DIR").unwrap_or_else(|_| {
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../..")
                .to_string_lossy()
                .into_owned()
        });
        let configured = std::env::var("ABS_CORE_COMMAND").unwrap_or_else(|_| "python run.py".to_string());
        let mut parts = configured.split_whitespace();
        let executable = parts.next()?;
        let mut command = Command::new(executable);
        command.args(parts);
        (command, Some(PathBuf::from(repo)), false)
    };

    if let Some(dir) = working_dir {
        command.current_dir(dir);
    }
    if std::env::var_os("ABS_DATA_DIR").is_none() {
        if let Ok(data_dir) = app.path().app_data_dir() {
            // Pass configuration through the environment so it works for
            // both `python run.py serve` and a packaged sidecar. Appending a
            // global argparse option after `serve` is rejected by argparse.
            let _ = std::fs::create_dir_all(&data_dir);
            command.env("ABS_DATA_DIR", data_dir);
        }
    }
    // The bundled entry point is `run.py`; source checkouts may override the
    // command and include `serve` themselves, so do not duplicate it.
    if bundled || !std::env::var("ABS_CORE_COMMAND").unwrap_or_default().split_whitespace().any(|part| part == "serve") {
        command.arg("serve");
    }
    let child = command
        .arg("--host")
        .arg("127.0.0.1")
        .arg("--port")
        .arg(port.to_string())
        .env("ABS_CORE_PORT", port.to_string())
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|error| eprintln!("无法启动 Core：{error}"))
        .ok()?;
    // Do not let the webview race Python/PyInstaller startup. A failed health
    // check after the grace period still returns the child so shutdown owns it.
    for _ in 0..50 {
        if core_is_healthy(port) {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    Some(child)
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_shell::init())
        .setup(|app| {
            app.manage(CoreChild(Mutex::new(start_core_if_needed(app))));
            Ok(())
        })
        .run(tauri::generate_context!(), |app, event| {
            if let RunEvent::Exit = event {
                if let Some(state) = app.try_state::<CoreChild>() {
                    if let Ok(mut child) = state.0.lock() {
                        if let Some(process) = child.as_mut() {
                            let _ = process.kill();
                            let _ = process.wait();
                        }
                        child.take();
                    }
                }
            }
        })
        .expect("error while running abs desktop");
}
