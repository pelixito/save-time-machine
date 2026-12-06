from dataclasses import dataclass
from pathlib import Path
from xml.dom import Node, minidom
from xml.dom.minidom import Element

XSI = "http://www.w3.org/2001/XMLSchema-instance"
MAX_GOLD = 2_147_483_647
MAX_STACK = 999

# Recognize common vanilla materials even if the player only has one.
MATERIAL_IDS = {
    "74", "80", "82", "84", "86", "92", "330", "334", "335", "336", "337",
    "338", "382", "384", "386", "388", "390", "709", "766", "767", "768",
    "769", "771", "909", "910",
}


def children(node: Element, *names: str) -> list[Element]:
    return [child for child in node.childNodes if child.nodeType == Node.ELEMENT_NODE and child.tagName in names]


def value(node: Element, *names: str) -> str:
    fields = children(node, *names)
    if not fields:
        return ""
    return "".join(part.data for part in fields[0].childNodes if part.nodeType == Node.TEXT_NODE).strip()


@dataclass(frozen=True)
class EditableValue:
    label: str
    original: int
    minimum: int
    maximum: int
    nodes: tuple[Element, ...]


def numeric_field(label: str, nodes: list[Element], minimum: int, maximum: int) -> EditableValue | None:
    if not nodes or any(len(node.childNodes) != 1 or node.firstChild.nodeType != Node.TEXT_NODE for node in nodes):
        return None
    raw = nodes[0].firstChild.data.strip()
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10:
        return None
    amount = int(raw)
    if not minimum <= amount <= maximum:
        return None
    return EditableValue(label, amount, minimum, maximum, tuple(nodes))


class FarmEditor:
    def __init__(self, data: Path, farm: str) -> None:
        self.save = minidom.parse(str(data / farm))
        self.info = minidom.parse(str(data / "SaveGameInfo"))
        self.farm = farm
        players = children(self.save.documentElement, "player")
        menu = self.info.documentElement
        if self.save.documentElement.tagName != "SaveGame" or len(players) != 1 or menu.tagName != "Farmer":
            raise ValueError("Не удалось распознать сохранение фермы.")
        player = players[0]
        self.fields: dict[str, EditableValue] = {}
        gold = numeric_field("Золото", children(player, "money") + children(menu, "money"), 0, MAX_GOLD)
        if gold and children(player, "money"):
            self.fields["gold"] = gold

        inventories = children(player, "items")
        menus = children(menu, "items")
        if not inventories:
            return
        items = children(inventories[0], "Item")
        mirrors = children(menus[0], "Item") if menus else []
        if menus and len(items) != len(mirrors):
            return

        for slot, item in enumerate(items):
            kind = item.getAttributeNS(XSI, "type")
            item_id = value(item, "itemId", "parentSheetIndex")
            stacks = children(item, "Stack", "stack")
            if kind not in {"Object", "ColoredObject"} or value(item, "bigCraftable") == "true":
                continue
            if any(value(item, flag) == "true" for flag in ("questItem", "specialItem")) or not stacks:
                continue
            label = value(item, "name", "Name", "DisplayName") or item_id
            if not label:
                continue
            if mirrors:
                mirror = mirrors[slot]
                if mirror.getAttributeNS(XSI, "type") != kind or value(mirror, "itemId", "parentSheetIndex") != item_id:
                    continue
                stacks += children(mirror, "Stack", "stack")
            field = numeric_field(f"{slot + 1} · {label}", stacks, 1, MAX_STACK)
            if field and (field.original > 1 or item_id in MATERIAL_IDS):
                self.fields[str(slot)] = field

    def write(self, data: Path, changes: dict[str, int]) -> None:
        for key, amount in changes.items():
            field = self.fields[key]
            if type(amount) is not int or not field.minimum <= amount <= field.maximum:
                raise ValueError(f"{field.label}: допустимо от {field.minimum} до {field.maximum}.")
        try:
            for key, amount in changes.items():
                for node in self.fields[key].nodes:
                    node.firstChild.data = str(amount)
            (data / self.farm).write_bytes(self.save.toxml(encoding="utf-8"))
            (data / "SaveGameInfo").write_bytes(self.info.toxml(encoding="utf-8"))
        finally:
            self.save.unlink()
            self.info.unlink()
