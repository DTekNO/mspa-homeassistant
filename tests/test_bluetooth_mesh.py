"""Verify the Wi-Fi provisioning exchange against encrypted Mesh frames."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from custom_components.mspa.mesh import transport
from custom_components.mspa.mesh.mesh import Profile, ProxyAssembler
from custom_components.mspa.mesh.protocol import MeshSession, decode_status, wifi_settings_payload


class WifiMeshTests(IsolatedAsyncioTestCase):
    async def test_wifi_payload_is_segmented_across_sequence_boundary_and_acknowledged(self):
        profile = Profile("MSpa", "Mono", "abc", 0x0144, bytes(range(16)), bytes(range(16, 32)))
        first_sequence = 0x1FFD
        payload = wifi_settings_payload(
            "Spa Network", "test-password", "https://example.invalid/", "ticket", "token",
        )
        reserve = AsyncMock(return_value=first_sequence)
        session = MeshSession(profile, reserve, lambda status: None, source=0x7FFC)
        incoming = ProxyAssembler()
        access = transport.AccessAssembler()
        received = []
        completed = []

        async def write(_characteristic, packet, **_):
            message = incoming.feed(packet)
            if message is None:
                return
            decoded = transport.decode_network(profile.net_key, 0, message[1])
            received.append(decoded["sequence"])
            self.assertEqual(decoded["destination"], profile.unicast_address)
            if assembled := access.feed(decoded):
                completed.append(transport.upper_decrypt(
                    profile.app_key, 0, assembled["sequence"], assembled["source"],
                    assembled["destination"], assembled["encrypted"],
                ))
                ack_packet = transport.encode_network(
                    profile.net_key, 0, 10, profile.unicast_address, session.source,
                    assembled["ack"], ctl=True,
                )
                session.feed(bytes(1) + ack_packet)

        session.client = SimpleNamespace(is_connected=True, mtu_size=23, write_gatt_char=write)
        self.assertTrue(await session.send_wifi_settings(payload))
        packet_count = (len(payload) + 4 + 11) // 12
        reserve.assert_awaited_once_with(0, packet_count)
        self.assertEqual(received, list(range(first_sequence, first_sequence + packet_count)))
        self.assertEqual(
            completed, [payload[:3] + bytes([(first_sequence % 254) + 1]) + payload[4:]]
        )


def test_unknown_model_attribute_does_not_discard_the_temperature_reading():
    status = bytes.fromhex("d3220901010a 080100 99015a 09014c 0a014b")
    assert decode_status(status) == {
        "temperature_unit": 0,
        "temperature_setting": 76,
        "water_temperature": 75,
    }
