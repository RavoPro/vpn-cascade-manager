import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import vcm_network


class ClientSubnetTests(unittest.TestCase):
    def test_reads_arbitrary_client_subnet(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "vpn-cascade"
            config.write_text(
                "VCM_UPLINK_IFACE=eth0\n"
                "VCM_AWG_CLIENT_SUBNET=10.8.251.0/24\n"
            )
            with patch.object(vcm_network, "CONFIG", config):
                self.assertEqual(
                    str(vcm_network.get_client_subnet()),
                    "10.8.251.0/24",
                )

    def test_reads_interface_address_as_network(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "vpn-cascade"
            config.write_text("VCM_AWG_CLIENT_SUBNET=10.9.4.1/23\n")
            with patch.object(vcm_network, "CONFIG", config):
                self.assertEqual(
                    str(vcm_network.get_client_subnet()),
                    "10.9.4.0/23",
                )

    def test_source_conflict_uses_detected_client_subnet(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "vpn-cascade"
            config.write_text("VCM_AWG_CLIENT_SUBNET=10.8.251.0/24\n")
            with patch.object(vcm_network, "CONFIG", config):
                self.assertTrue(vcm_network.source_conflicts("10.8.251.12"))
                self.assertFalse(vcm_network.source_conflicts("10.8.224.12"))
                self.assertTrue(vcm_network.source_conflicts("172.30.70.12"))

    def test_rejects_non_ipv4_and_unusable_prefix(self):
        for value in ("2001:db8::/64", "10.8.1.1/32"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "vpn-cascade"
                config.write_text(f"VCM_AWG_CLIENT_SUBNET={value}\n")
                with patch.object(vcm_network, "CONFIG", config):
                    with self.assertRaises(ValueError):
                        vcm_network.get_client_subnet()


if __name__ == "__main__":
    unittest.main()
