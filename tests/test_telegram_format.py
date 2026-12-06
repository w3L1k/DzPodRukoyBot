import unittest

from study_assistant.telegram_format import format_markdown, markdown_parser, utf16_length


def entity_text(text, entity):
    units = text.encode("utf-16-le")
    left = entity["offset"] * 2
    right = left + entity["length"] * 2
    return units[left:right].decode("utf-16-le")


@unittest.skipUnless(markdown_parser(), "Optional Markdown parser is not installed")
class TelegramFormatTest(unittest.TestCase):
    def test_status_heading_and_bullets(self):
        message, = format_markdown("### Статус\n\n- Домашних заданий: **0**\n- Напоминаний: **0**")
        self.assertEqual(message["text"], "Статус\n\n• Домашних заданий: 0\n• Напоминаний: 0")
        self.assertEqual(
            [entity_text(message["text"], entity) for entity in message["entities"]],
            ["Статус", "0", "0"],
        )
        self.assertTrue(all(entity["type"] == "bold" for entity in message["entities"]))

    def test_utf16_offsets_and_code_inside_bold(self):
        message, = format_markdown("🧪 **Найден `lab2.sql` и [ссылка](https://example.com)**")
        entities = [(entity["type"], entity_text(message["text"], entity)) for entity in message["entities"]]
        self.assertEqual(entities, [
            ("bold", "Найден"), ("code", "lab2.sql"), ("bold", "и ссылка"), ("text_link", "ссылка"),
        ])
        self.assertEqual(message["entities"][0]["offset"], 3)
        self.assertEqual(message["entities"][-1]["url"], "https://example.com")

    def test_code_and_literal_plain_text(self):
        message, = format_markdown("Путь: <work>&_\n\n```sql\nSELECT 1;\n```")
        self.assertEqual(message["text"], "Путь: <work>&_\n\nSELECT 1;")
        code, = message["entities"]
        self.assertEqual((code["type"], code["language"], entity_text(message["text"], code)),
                         ("pre", "sql", "SELECT 1;"))

    def test_chunks_preserve_active_formatting(self):
        message = "**" + "🧪" * 1900 + "**"
        parts = format_markdown(message)
        self.assertEqual("".join(part["text"] for part in parts), "🧪" * 1900)
        self.assertEqual(len(parts), 2)
        for part in parts:
            self.assertLessEqual(utf16_length(part["text"]), 4096)
            self.assertEqual(part["entities"], [
                {"type": "bold", "offset": 0, "length": utf16_length(part["text"])},
            ])
