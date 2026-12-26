from enum import Enum

from pydantic import BaseModel


class StorageModeEnum(str, Enum):
    AUTO = "auto"
    MANUAL = "manual"


class StorageStatus(BaseModel):
    mode: StorageModeEnum
    # Letöltésekre használható teljes kapacitás (auto: foglalt + lemez szabad helye)
    capacity_bytes: int
    # Torrentek által ténylegesen foglalt hely
    used_bytes: int
    # Még szabadon használható hely
    free_bytes: int
    # A futó letöltések még hiányzó, kijelölt bájtjai
    pending_bytes: int
    # Mindig szabadon tartott biztonsági tartalék
    reserve_bytes: int
    # A letöltési könyvtárat tartalmazó lemez adatai
    disk_total_bytes: int
    disk_free_bytes: int
    # Seedben tartott, de hely esetén törölhető torrentek
    evictable_count: int
    evictable_bytes: int

    @property
    def available_bytes(self) -> int:
        """Szabad hely a kézi korlát túllépésével csökkentve (lehet negatív).

        A `free_bytes` megjelenítésre való, ezért nullánál nem kisebb. Számoláshoz
        ez kell, különben a túllépés mértéke elveszne."""
        return self.free_bytes - max(0, self.used_bytes - self.capacity_bytes)
