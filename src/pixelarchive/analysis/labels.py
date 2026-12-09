"""Malay names for model labels (COCO, used by RT-DETR and the fake detector).

AI tags are stored under the model's English label, so one rejection hides the tag in every
language; the Malay name is added when the tag is shown and when search text is built.
"""

MS = {
    "person": "orang",
    "bicycle": "basikal",
    "car": "kereta",
    "motorcycle": "motosikal",
    "airplane": "kapal terbang",
    "bus": "bas",
    "train": "kereta api",
    "truck": "lori",
    "boat": "bot",
    "traffic light": "lampu isyarat",
    "fire hydrant": "pili bomba",
    "stop sign": "papan tanda berhenti",
    "parking meter": "meter letak kereta",
    "bench": "bangku",
    "bird": "burung",
    "cat": "kucing",
    "dog": "anjing",
    "horse": "kuda",
    "sheep": "biri-biri",
    "cow": "lembu",
    "elephant": "gajah",
    "bear": "beruang",
    "zebra": "zebra",
    "giraffe": "zirafah",
    "backpack": "beg galas",
    "umbrella": "payung",
    "handbag": "beg tangan",
    "tie": "tali leher",
    "suitcase": "beg pakaian",
    "frisbee": "frisbi",
    "skis": "ski",
    "snowboard": "papan salji",
    "sports ball": "bola",
    "kite": "layang-layang",
    "baseball bat": "pemukul besbol",
    "baseball glove": "sarung tangan besbol",
    "skateboard": "papan luncur",
    "surfboard": "papan luncur air",
    "tennis racket": "raket tenis",
    "bottle": "botol",
    "wine glass": "gelas wain",
    "cup": "cawan",
    "fork": "garpu",
    "knife": "pisau",
    "spoon": "sudu",
    "bowl": "mangkuk",
    "banana": "pisang",
    "apple": "epal",
    "sandwich": "sandwic",
    "orange": "oren",
    "broccoli": "brokoli",
    "carrot": "lobak merah",
    "hot dog": "hot dog",
    "pizza": "piza",
    "donut": "donat",
    "cake": "kek",
    "chair": "kerusi",
    "couch": "sofa",
    "potted plant": "pokok pasu",
    "bed": "katil",
    "dining table": "meja makan",
    "toilet": "tandas",
    "tv": "televisyen",
    "laptop": "komputer riba",
    "mouse": "tetikus",
    "remote": "alat kawalan jauh",
    "keyboard": "papan kekunci",
    "cell phone": "telefon bimbit",
    "microwave": "ketuhar gelombang mikro",
    "oven": "ketuhar",
    "toaster": "pembakar roti",
    "sink": "sinki",
    "refrigerator": "peti sejuk",
    "book": "buku",
    "clock": "jam",
    "vase": "pasu",
    "scissors": "gunting",
    "teddy bear": "patung beruang",
    "hair drier": "pengering rambut",
    "toothbrush": "berus gigi",
}


# Older COCO/VOC spellings some checkpoints use (RT-DETR's config has these).
ALIASES = {
    "motorbike": "motorcycle",
    "aeroplane": "airplane",
    "sofa": "couch",
    "pottedplant": "potted plant",
    "diningtable": "dining table",
    "tvmonitor": "tv",
}


def canonical(label: str) -> str:
    """The label as tags store it: lower case, current COCO spelling."""
    name = " ".join(label.split()).lower()
    return ALIASES.get(name, name)


def translate(name: str, lang: str) -> str:
    """The label in `lang` when we know it, otherwise as stored."""
    if lang == "ms":
        return MS.get(name, name)
    return name


def all_names(name: str) -> list[str]:
    """Every name a label is known by, for search text."""
    ms = MS.get(name)
    return [name, ms] if ms and ms != name else [name]
