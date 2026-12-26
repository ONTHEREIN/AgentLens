#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    agentlens_probe_lib::run();
}
