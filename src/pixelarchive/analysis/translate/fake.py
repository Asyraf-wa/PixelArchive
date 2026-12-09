"""Word-for-word "translation" for tests: a few words to Malay, the rest unchanged."""

WORDS = {
    "a": "",
    "mostly": "kebanyakannya",
    "red": "merah",
    "green": "hijau",
    "blue": "biru",
    "picture": "gambar",
}


class FakeTranslator:
    provider = "fake"
    model = "fake-words-ms"

    def __init__(self, **_: object) -> None:
        pass

    def load(self, device: str) -> None:
        pass

    def translate(self, texts: list[str], target: str) -> list[str]:
        out = []
        for text in texts:
            words = [WORDS.get(w.lower().strip(".,"), w) for w in text.split()]
            out.append(" ".join(w for w in words if w))
        return out
