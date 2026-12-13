"""Deterministic, zero-LLM routing for common Neurovia intents.

The router deliberately handles only clear signals. Ambiguous messages fall back
to the conversational role; they are never forced into a specialist mode merely
because an old topic appears in the context.
"""

import re


class RoleRouter:
    """Select a response role without spending a separate Groq request."""

    _RULES = (
        ("math_tutor", re.compile(
            r"\b(математик\w*|уравнен\w*|дискриминант\w*|"
            r"производн\w*|интеграл\w*|квадратн\w* корн\w*|"
            r"реши\s+(?:пример|задач|уравнен)|"
            r"вычисли|найди\s+(?:значение|корн\w*))\b", re.I)),
        ("coder", re.compile(
            r"\b(python|питон|javascript|typescript|sql|код\w*|"
            r"программир\w*|программ\w*|traceback|стектрейс|"
            r"ошибк\w* в коде|функци\w* в python|"
            r"класс\w* в python|api|рефактор\w*)\b", re.I)),
        ("physics_tutor", re.compile(
            r"\b(физик\w*|скорост\w*|ускорен\w*|сил\w* тяжест\w*|"
            r"ньютон\w*|электрическ\w* ток|напряжен\w*|"
            r"сопротивлен\w*|механик\w*)\b", re.I)),
        ("chem_tutor", re.compile(
            r"\b(хими\w*|реакци\w*|валентност\w*|молекул\w*|"
            r"атом\w*|окислен\w*|формул\w* веществ\w*)\b", re.I)),
        ("bio_tutor", re.compile(
            r"\b(биологи\w*|клетк\w*|днк|рнк|организм\w*|"
            r"эволюци\w*|фотосинтез\w*)\b", re.I)),
        ("history_tutor", re.compile(
            r"\b(истори\w*|войн\w*|революци\w*|импери\w*|"
            r"историческ\w* событи\w*)\b", re.I)),
        ("geo_tutor", re.compile(
            r"\b(географи\w*|климат\w*|материк\w*|"
            r"океан\w*|столиц\w*|географическ\w*)\b", re.I)),
        ("social_tutor", re.compile(
            r"\b(обществознани\w*|социологи\w*|государств\w*|"
            r"политическ\w* систем\w*|социальн\w* институт\w*)\b", re.I)),
        ("translator", re.compile(
            r"\b(переведи|перевод\w*|как будет по[- ]английски|"
            r"переведи на (?:английский|русский|немецкий|французский))\b", re.I)),
        ("eng_tutor", re.compile(
            r"\b(английск\w* язык|english|грамматик\w* английск\w*|"
            r"времена в английском|практика английского)\b", re.I)),
        ("rus_tutor", re.compile(
            r"\b(орфографи\w*|пунктуаци\w*|грамматик\w* русского|"
            r"разбор предложени\w*|запят\w*|правописани\w*)\b", re.I)),
        ("comedian", re.compile(
            r"\b(расскажи анекдот|пошути|придумай шутк\w*|"
            r"смешн\w* шутк\w*|рассмеши)\b", re.I)),
        ("storyteller", re.compile(
            r"\b(расскажи сказк\w*|придумай истор\w*|"
            r"напиши рассказ|сочини рассказ|хоррор-истори\w*)\b", re.I)),
        ("writer", re.compile(
            r"\b(напиши текст|составь письм\w*|напиши пост|"
            r"перепиши текст|отредактируй|сформулируй)\b", re.I)),
        ("philosopher", re.compile(
            r"\b(философ\w*|смысл жизни|свободн\w* вол\w*|"
            r"моральн\w* дилемм\w*)\b", re.I)),
        ("psychologist", re.compile(
            r"\b(мне тревожно|мне страшно|поговори со мной|"
            r"мне плохо|я переживаю|психологическ\w* поддержк\w*)\b", re.I)),
        ("coach", re.compile(
            r"\b(составь план|помоги организовать|как не откладывать|"
            r"мотивируй|поставить цель)\b", re.I)),
    )

    _MUSIC_LOOKUP = re.compile(
        r"\b(что (?:это )?за (?:песня|трек|композици\w*|музык\w*)|"
        r"(?:угадай|определи|узнай|найди) (?:мне )?"
        r"(?:эту )?(?:песн\w*|трек\w*|композици\w*)|"
        r"что (?:сейчас )?играет|как называется (?:эта )?(?:песня|трек)|"
        r"кто по[её]т|название (?:песни|трека)|"
        r"найди по словам|по строчк\w* из песн\w*)\b",
        re.I,
    )
    _BARE_MUSIC_LOOKUP = re.compile(
        r"^(?:"
        r"что\s+(?:это\s+)?за\s+(?:песн\w*|трек\w*|композици\w*|музык\w*)|"
        r"что\s+(?:сейчас\s+)?играет|"
        r"кто\s+(?:это\s+)?по[её]т|"
        r"(?:угадай|определи|узнай)\s+(?:мне\s+)?(?:эту\s+)?(?:песн\w*|трек\w*|композици\w*)|"
        r"(?:название|как\s+называется)\s+(?:этой\s+)?(?:песн\w*|трек\w*)"
        r")$",
        re.I,
    )
    _MUSIC_ACTION = re.compile(
        r"\b(скачай|скачать|пришли|скинь|отправь|найди|поищи|дай)\b",
        re.I,
    )
    _MUSIC_OBJECT = re.compile(
        r"\b(песн\w*|трек\w*|музык\w*|аудио|композици\w*|мелоди\w*)\b",
        re.I,
    )
    _MUSIC_REFERENCE = re.compile(r"\b(эту|этот|этого|её|ее|его|той|тот)\b", re.I)
    _MUSIC_CREATE = re.compile(
        r"\b(сочини|напиши|придумай|создай)\b.{0,50}\b(песн\w*|куплет\w*|припев\w*)\b",
        re.I,
    )
    _MUSIC_CONTINUATION = re.compile(
        r"\b(продолжи|продолжение|следующую строчку|следующий куплет)\b",
        re.I,
    )
    _NON_MUSIC_CONTINUATION = re.compile(
        r"\b(код\w*|программ\w*|объяснен\w*|рассказ\w*|истори\w*|пример\w*)\b",
        re.I,
    )
    _SINGER_LOOKUP = re.compile(
        r"\b(продолжи|продолжение|угадай|определи|узнай|"
        r"что (?:это )?за (?:песня|трек)|кто по[её]т|название трека|найди песню)\b",
        re.I,
    )

    @classmethod
    def is_bare_music_lookup(cls, text: str) -> bool:
        """Return True only for a short identification question without a clue."""
        normalized = re.sub(r"\s+", " ", (text or "").strip().casefold())
        normalized = re.sub(r"[?!.,;:…]+$", "", normalized).replace("ё", "е")
        return bool(cls._BARE_MUSIC_LOOKUP.fullmatch(normalized))

    @classmethod
    def is_music_lookup_request(cls, text: str) -> bool:
        """True when karaoke text asks to identify/search, not invent lyrics."""
        return bool(cls._SINGER_LOOKUP.search(text or ""))

    @classmethod
    def resolve(
        cls,
        text: str,
        previous_context: str = "",
        *,
        has_recent_song: bool = False,
    ) -> str:
        """Return a known role; ambiguous input safely remains conversational."""
        value = (text or "").strip()
        if not value:
            return "friend"

        has_music_action = bool(cls._MUSIC_ACTION.search(value))
        has_music_object = bool(cls._MUSIC_OBJECT.search(value))
        has_music_reference = bool(cls._MUSIC_REFERENCE.search(value))
        refers_to_previous_music = (
            has_music_reference
            and bool(cls._MUSIC_OBJECT.search(previous_context or ""))
        )
        refers_to_recent_song = has_recent_song and has_music_reference

        # A remembered song is relevant only when the current message points
        # back to it ("send it/her"). Generic actions such as "give advice"
        # must not become music searches merely because a song was selected
        # earlier in the conversation.
        if cls._MUSIC_LOOKUP.search(value) or (
            has_music_action
            and (
                has_music_object
                or refers_to_previous_music
                or refers_to_recent_song
            )
        ):
            return "music_downloader"

        if cls._MUSIC_CREATE.search(value):
            return "singer"

        continuation_words = re.findall(r"[^\W_]+", value, re.UNICODE)
        if (
            cls._MUSIC_CONTINUATION.search(value)
            and (has_recent_song or len(continuation_words) >= 5)
            and not cls._NON_MUSIC_CONTINUATION.search(value)
        ):
            return "music_downloader"

        for role, pattern in cls._RULES:
            if pattern.search(value):
                return role

        if re.search(r"\b(объясни|расскажи|что такое|почему|как работает|"
                     r"в чём разница|в чем разница)\b", value, re.I):
            return "expert"

        return "friend"
