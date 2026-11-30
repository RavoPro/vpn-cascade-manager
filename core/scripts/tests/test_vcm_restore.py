import importlib.util
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SCRIPT = Path(__file__).resolve().parents[1] / "vcm-restore.py"
SPEC = importlib.util.spec_from_file_location("vcm_restore", SCRIPT)
VCM = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VCM)


class RestoreValidationTests(unittest.TestCase):
    def valid_registry(self):
        return {
            "adm09": {
                "source": "10.8.0.9",
                "expected_ip": "1.1.1.1",
                "endpoint_ip": "1.1.1.1",
                "endpoint_port": 51820,
                "gateway": "172.30.70.9",
                "wan_ip": "172.30.71.9",
                "route_table": 109,
                "priority": 1,
                "auto": True,
            }
        }

    def test_private_tunnel_source_is_allowed(self):
        self.assertEqual(len(VCM.validate_registry(self.valid_registry())), 1)

    def test_reserved_adm07_is_rejected(self):
        data = self.valid_registry()
        data["adm07"] = data.pop("adm09")
        with self.assertRaises(ValueError):
            VCM.validate_registry(data)

    def test_duplicate_route_table_is_rejected(self):
        data = self.valid_registry()
        data["adm10"] = dict(data["adm09"], gateway="172.30.70.10",
                             wan_ip="172.30.71.10", priority=2)
        with self.assertRaises(ValueError):
            VCM.validate_registry(data)

    def test_systemd_dropin_is_restored_to_systemd_directory(self):
        target = VCM.destination_for(
            "host/systemd/vpn-panel.service.d/10-state.conf"
        )
        self.assertEqual(
            target,
            Path("/etc/systemd/system/vpn-panel.service.d/10-state.conf")
        )

    def test_vcm_network_helper_is_restored(self):
        target = VCM.destination_for("host/usr/local/sbin/vcm_network.py")
        self.assertEqual(target, Path("/usr/local/sbin/vcm_network.py"))

    def test_vcm_network_environment_is_restored(self):
        target = VCM.destination_for("host/etc/default/vpn-cascade")
        self.assertEqual(target, Path("/etc/default/vpn-cascade"))

    def test_main_amnezia_config_is_never_restored(self):
        self.assertIsNone(VCM.destination_for("amnezia/awg0.conf"))
        self.assertIsNone(VCM.destination_for("docker/containers.json"))
        self.assertIsNone(VCM.destination_for("host/network/routes.json"))

    def test_atomic_write_preserves_requested_owner(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            VCM.atomic_write(
                target, b'{"mode":"AUTO"}', 0o600,
                uid=os.getuid(), gid=os.getgid(),
            )
            stat = target.stat()
            self.assertEqual(stat.st_uid, os.getuid())
            self.assertEqual(stat.st_gid, os.getgid())
            self.assertEqual(stat.st_mode & 0o777, 0o600)

    def test_rollback_restores_original_owner_and_mode(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            target.write_bytes(b'original')
            target.chmod(0o640)
            snapshots = {}
            changed = []
            VCM.snapshot_file(target, snapshots, changed)
            VCM.atomic_write(
                target, b'changed', 0o600,
                uid=os.getuid(), gid=os.getgid(),
            )
            errors = VCM.rollback_files(snapshots, changed)
            self.assertEqual(errors, [])
            self.assertEqual(target.read_bytes(), b'original')
            stat = target.stat()
            self.assertEqual(stat.st_uid, os.getuid())
            self.assertEqual(stat.st_gid, os.getgid())
            self.assertEqual(stat.st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
