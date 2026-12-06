import base64
import ctypes
import json
from dataclasses import dataclass
from pathlib import Path

# BinaryWriter string record used by the Windows game, with a 7-bit byte count.
# Format reference: https://github.com/dizzyfrogs/stagstation
HEADER = bytes.fromhex("0001000000ffffffff01000000000000000601000000")
END = b"\x0b"
SAVE_KEY = b"UKu52ePUBwetZ9wNX88o54dnfKRu0T1l"
SLOTS = {str(number): f"user{number}.dat" for number in range(1, 5)}


def aes(data: bytes, decrypt: bool) -> bytes:
    """Use Windows CNG for the game's AES-256 ECB format."""
    cng = ctypes.WinDLL("bcrypt")
    pointer, size = ctypes.c_void_p, ctypes.c_ulong
    functions = {
        "BCryptOpenAlgorithmProvider": (ctypes.POINTER(pointer), ctypes.c_wchar_p, ctypes.c_wchar_p, size),
        "BCryptSetProperty": (pointer, ctypes.c_wchar_p, pointer, size, size),
        "BCryptGenerateSymmetricKey": (pointer, ctypes.POINTER(pointer), pointer, size, pointer, size, size),
        "BCryptEncrypt": (pointer, pointer, size, pointer, pointer, size, pointer, size, ctypes.POINTER(size), size),
        "BCryptDecrypt": (pointer, pointer, size, pointer, pointer, size, pointer, size, ctypes.POINTER(size), size),
        "BCryptDestroyKey": (pointer,),
        "BCryptCloseAlgorithmProvider": (pointer, size),
    }
    for name, signature in functions.items():
        getattr(cng, name).argtypes = signature
        getattr(cng, name).restype = ctypes.c_long

    def check(result: int) -> None:
        if result < 0:
            raise OSError(f"Ошибка AES Windows: 0x{result & 0xFFFFFFFF:08X}")

    algorithm, key = pointer(), pointer()
    check(cng.BCryptOpenAlgorithmProvider(ctypes.byref(algorithm), "AES", None, 0))
    try:
        mode = ctypes.create_unicode_buffer("ChainingModeECB")
        check(cng.BCryptSetProperty(algorithm, "ChainingMode", mode, ctypes.sizeof(mode), 0))
        key_bytes = ctypes.create_string_buffer(SAVE_KEY)
        check(cng.BCryptGenerateSymmetricKey(algorithm, ctypes.byref(key), None, 0, key_bytes, len(SAVE_KEY), 0))
        try:
            operation = cng.BCryptDecrypt if decrypt else cng.BCryptEncrypt
            source = ctypes.create_string_buffer(data)
            output, written = ctypes.create_string_buffer(len(data)), size()
            check(operation(key, source, len(data), None, None, 0, output, len(output), ctypes.byref(written), 0))
            return output.raw[:written.value]
        finally:
            cng.BCryptDestroyKey(key)
    finally:
        cng.BCryptCloseAlgorithmProvider(algorithm, 0)


def length_prefix(length: int) -> bytes:
    prefix = bytearray()
    while length >= 128:
        prefix.append((length & 127) | 128)
        length >>= 7
    prefix.append(length)
    return bytes(prefix)


def unique_keys(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("В сейве есть повторяющиеся поля.")
        result[key] = value
    return result


def decode(raw: bytes) -> dict:
    if not raw.startswith(HEADER) or not raw.endswith(END):
        raise ValueError("Формат файла Silksong не распознан.")
    length, offset = 0, len(HEADER)
    for shift in range(0, 35, 7):
        if offset >= len(raw) - 1:
            raise ValueError("Неполный файл Silksong.")
        byte = raw[offset]
        offset += 1
        length |= (byte & 127) << shift
        if byte < 128:
            break
    if length != len(raw) - offset - 1 or raw[len(HEADER):offset] != length_prefix(length):
        raise ValueError("Длина сохранения Silksong не совпадает с заголовком.")
    encrypted = base64.b64decode(raw[offset:-1], validate=True)
    if not encrypted or len(encrypted) % 16:
        raise ValueError("Внутренний блок Silksong повреждён.")
    payload = aes(encrypted, decrypt=True)
    padding = payload[-1]
    if not 1 <= padding <= 16 or payload[-padding:] != bytes([padding]) * padding:
        raise ValueError("Не удалось расшифровать сейв Silksong.")
    document = json.loads(payload[:-padding].decode("utf-8-sig"), object_pairs_hook=unique_keys)
    if not isinstance(document, dict) or not isinstance(document.get("playerData"), dict):
        raise ValueError("В сейве Silksong не найден раздел ресурсов.")
    return document


def encode(document: dict) -> bytes:
    payload = json.dumps(document, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    padding = 16 - (len(payload) % 16)
    encrypted = base64.b64encode(aes(payload + bytes([padding]) * padding, decrypt=False))
    return HEADER + length_prefix(len(encrypted)) + encrypted + END


@dataclass(frozen=True)
class Resource:
    label: str
    original: int
    minimum: int
    maximum: int


class SilksongEditor:
    def __init__(self, data: Path, slot: str) -> None:
        if slot not in SLOTS:
            raise ValueError("Выбери один из четырёх слотов Silksong.")
        self.filename = SLOTS[slot]
        self.document = decode((data / self.filename).read_bytes())
        player = self.document["playerData"]
        self.fields: dict[str, Resource] = {}
        upgrades = player.get("ToolPouchUpgrades", 0)
        shard_capacity = 400 + 100 * upgrades if type(upgrades) is int and 0 <= upgrades <= 4 else 400
        for key, label, maximum in (
            ("geo", "Розарии", 999_999),
            ("ShellShards", "Осколки панциря", shard_capacity),
        ):
            amount = player.get(key)
            if type(amount) is int and 0 <= amount <= maximum:
                self.fields[key] = Resource(label, amount, 0, maximum)

    def write(self, data: Path, changes: dict[str, int]) -> None:
        for key, amount in changes.items():
            field = self.fields[key]
            if type(amount) is not int or not field.minimum <= amount <= field.maximum:
                raise ValueError(f"{field.label}: допустимо от {field.minimum} до {field.maximum}.")
        self.document["playerData"].update(changes)
        encoded = encode(self.document)
        if decode(encoded) != self.document:
            raise ValueError("Не удалось проверить изменённый сейв Silksong.")
        (data / self.filename).write_bytes(encoded)
