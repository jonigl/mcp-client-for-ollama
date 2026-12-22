"""Images are declared to the provider with their real media type."""

import base64
import unittest

from mcp_client_for_ollama.utils.images import apply_images


class TestApplyImages(unittest.TestCase):
    """The data URL built for each image of a user message."""

    def _data_url(self, data: bytes) -> tuple[str, str]:
        encoded = base64.b64encode(data).decode("ascii")
        messages = apply_images([{"role": "user", "content": "look", "images": [encoded]}])
        self.assertEqual(messages[0]["content"][0], {"type": "text", "text": "look"})
        return messages[0]["content"][1]["image_url"]["url"], encoded

    def test_media_type_matches_the_image(self):
        for media_type, header in {
            "image/png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
            "image/jpeg": b"\xff\xd8\xff\xe0\x00\x10JFIF",
            "image/gif": b"GIF89a\x01\x00\x01\x00",
            "image/webp": b"RIFF\x24\x00\x00\x00WEBPVP8 ",
        }.items():
            with self.subTest(media_type):
                url, encoded = self._data_url(header)
                self.assertEqual(url, f"data:{media_type};base64,{encoded}")

    def test_unknown_format_is_sent_as_jpeg(self):
        url, encoded = self._data_url(b"unknown image")
        self.assertEqual(url, f"data:image/jpeg;base64,{encoded}")

    def test_each_image_keeps_its_own_type(self):
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00").decode("ascii")
        jpeg = base64.b64encode(b"\xff\xd8\xff\xdb").decode("ascii")
        messages = apply_images([{"role": "user", "content": "", "images": [png, jpeg]}])
        urls = [part["image_url"]["url"] for part in messages[0]["content"][1:]]
        self.assertEqual(urls, [f"data:image/png;base64,{png}", f"data:image/jpeg;base64,{jpeg}"])


if __name__ == "__main__":
    unittest.main()
