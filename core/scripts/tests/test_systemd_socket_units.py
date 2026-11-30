import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]


class SocketActivationUnitTests(unittest.TestCase):
    def test_import_service_is_bound_to_socket_without_restart_loop(self):
        service = (ROOT / "core/systemd/vpn-import.service").read_text()
        self.assertIn("Sockets=vpn-import.socket", service)
        self.assertIn("Restart=no", service)
        self.assertNotIn("Restart=on-failure", service)

    def test_backup_service_is_bound_to_socket_without_restart_loop(self):
        service = (ROOT / "deploy/systemd/vcm-backup.service").read_text()
        self.assertIn("Sockets=vcm-backup.socket", service)
        self.assertIn("Restart=no", service)
        self.assertNotIn("Restart=on-failure", service)

    def test_socket_units_have_matching_unix_listeners(self):
        import_socket = (ROOT / "core/systemd/vpn-import.socket").read_text()
        backup_socket = (ROOT / "deploy/systemd/vcm-backup.socket").read_text()
        self.assertIn("ListenStream=/run/vpn-import.sock", import_socket)
        self.assertIn("ListenStream=/run/vcm-backup.sock", backup_socket)

    def test_backup_api_accepts_supported_release_versions(self):
        api = (ROOT / "core/scripts/vcm-backup-api.py").read_text()
        for version in ("1.3.3", "1.3.4", "1.3.5"):
            self.assertIn(f'"{version}"', api)


if __name__ == "__main__":
    unittest.main()
