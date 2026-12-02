SUPPORTED_LANGUAGES = {"ru", "uz", "kk", "ky", "tg", "tk"}

_LANGUAGE_INSTRUCTIONS = {
    "kk": (
        "Пайдаланушыға көрінетін барлық мәтінді, сұрақтар мен жауаптарды табиғи қазақ тілінде, "
        "кирилл жазуымен бер. Пайдаланушы басқа тілде жазса да, таңдалған тілді сақта."
    ),
    "ky": (
        "Колдонуучуга көрүнгөн бардык текстти, суроолорду жана жоопторду табигый кыргыз тилинде, "
        "кирилл жазуусунда бер. Колдонуучу башка тилде жазса да, тандалган тилди сакта."
    ),
    "tg": (
        "Ҳамаи матнҳои барои корбар намоён, саволҳо ва ҷавобҳоро ба забони табиии тоҷикӣ бо хатти "
        "кириллӣ навис. Ҳатто агар корбар ба забони дигар нависад, забони интихобшударо нигоҳ дор."
    ),
    "tk": (
        "Ulanyja görünýän ähli tekstleri, soraglary we jogaplary tebigy türkmen dilinde, latyn elipbiýinde "
        "ýaz. Ulanyjy başga dilde ýazsa-da, saýlanan dili sakla."
    ),
}


def language_instruction(language: str) -> str:
    if language == "uz":
        return (
            "Barcha foydalanuvchiga ko‘rinadigan matnlarni, savollarni va javoblarni tabiiy o‘zbek "
            "tilida lotin yozuvida yoz. Foydalanuvchi boshqa tilda yozsa ham, tanlangan tilni saqla. "
            "Kasbiy atamalarni zarur bo‘lsa asl shaklida qavs ichida ber."
        )
    if language in _LANGUAGE_INSTRUCTIONS:
        return _LANGUAGE_INSTRUCTIONS[language]
    return "Пиши все видимые пользователю тексты, вопросы и ответы на естественном русском языке."


def localized(language: str, russian: str, uzbek: str) -> str:
    return uzbek if language == "uz" else russian
