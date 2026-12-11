import re
from decimal import Decimal


PLAN = re.compile(r"\b(?:Starter|Team|Business)\b", re.I)
AMOUNT = r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d+)?"
FILE_SIZE = re.compile(rf"\b({AMOUNT})\s*(МиБ|ГиБ|MiB|GiB)\b", re.I)
AGE = re.compile(r"\b(\d+)\s*(?:дн(?:ей|я)|день|суток)\b", re.I)
ACKNOWLEDGEMENT = re.compile(r"\s*(?:да|подтверждаю|согласен|согласна|отправляй)[.! ]*", re.I)
EXISTING_TICKET = re.compile(r"(?:\b(?:отправлено|создано|зарегистрировано)\s+(?:ли\s+)?(?:это\s+)?"
                             r"(?:обращени[ея]|тикет)|(?:обращени[ея]|тикет)\s+"
                             r"(?:уже\s+)?(?:отправлено|создано|зарегистрировано))", re.I)
CITATION = re.compile(r"(?:(?:document_id|источник)\s*:?\s+)?([\w.-]+)(?:\s*,?\s*(?:v|version|версия)\s*(\d+))?",
                      re.I)


def citation(document):
    return f"[{document['document_id']} v{document['version']}]"


def ticket_answer(draft, last, question):
    if re.search(r"\b[ТT](?:\d+|-[a-f0-9]{16})\b", question, re.I):
        return None
    if draft:
        return ("draft", f"Подготовлен черновик обращения «{draft['payload']['subject']}». "
                "Чтобы отправить его, подтверди этот черновик отдельной командой.")
    send_existing = last and (ACKNOWLEDGEMENT.fullmatch(question) or
                              re.fullmatch(r"\s*отправь(?:те)?\s+(?:эт[оот]\s+)?(?:обращение|тикет|черновик)[.! ]*",
                                           question, re.I))
    if EXISTING_TICKET.search(question) or send_existing:
        if last and last["status"] == "pending":
            return "draft_pending", "Черновик ожидает подтверждения отдельной командой."
        if last and last.get("ticket"):
            return "ticket_confirmed", f"Обращение {last['ticket']['ticket_id']} уже зарегистрировано."
        return "no_ticket", "В этом диалоге нет зарегистрированного обращения. Если у тебя есть номер, напиши его."
    return None


def tool_answer(question, results):
    for name in ("get_ticket", "get_service_status"):
        result = results.get(name)
        if result is None:
            continue
        if "error" in result:
            return name, result["error"]
        if name == "get_ticket":
            labels = {"open": "открыто", "in_progress": "в работе", "closed": "закрыто"}
            status = labels.get(result["status"], result["status"])
            return name, f"Обращение {result['ticket_id']} {status}."
        labels = {"operational": "штатная работа", "degraded": "частичная деградация", "outage": "сбой"}
        status = labels.get(result["status"], result["status"])
        incident = f" Инцидент {result['incident_id']}." if result["incident_id"] else ""
        return (name, f"Сервис {result['service_id']} в регионе {result['region']} — {status}. "
                f"{result['description']}{incident}")
    account = results.get("get_account")
    if account and re.search(r"(?:какой|каков|проверь|узнай|назови)\s+[^.?!]{0,50}\bтариф\b", question, re.I):
        if not re.search(r"\bsso\b|\bsaml\b|файл|квот|хранилищ", question, re.I):
            return "get_account", account.get("error") or f"Текущий тариф вашей организации — {account['plan']}."
    return None


def tariff_rule(documents, plan, topic, value):
    row = re.compile(rf"\b{re.escape(plan)}\s*(?:[—–:-]\s*)?(?:хран(?:ится|ятся)\s+)?(?:до\s+)?"
                     rf"({value})(?!\w)", re.I)
    matches = []
    for document in documents:
        content = document["content"]
        if not topic.search(content):
            continue
        match = row.search(content)
        if match:
            matches.append((match.group(1), document))
    if matches and len({matched for matched, _ in matches}) == 1:
        return matches[0]
    return None


def mib(value, unit):
    amount = Decimal("".join(value.split()).replace(",", "."))
    return amount * (1024 if unit.casefold() in ("гиб", "gib") else 1)


def rule_answer(question, documents, account):
    if re.search(r"публичн\w* ссыл", question, re.I):
        tenant_rule = next((doc for doc in documents if doc["scope"] == "tenant"
                            and re.search(r"публичн\w* ссыл", doc["content"], re.I)), None)
        if tenant_rule:
            shared = next((doc for doc in documents if doc["scope"] == "public"
                           and re.search(r"ссылк[ауи].*администратор|администратор.*ссылк[ауи]", doc["content"], re.I)), None)
            local = f"{tenant_rule['content']} {citation(tenant_rule)}"
            if shared and not re.search(r"запрет|запрещ", tenant_rule["content"], re.I):
                actor = next((sentence.strip() for sentence in shared["content"].split(".")
                              if re.search(r"созда.*администратор", sentence, re.I)), "")
                if actor:
                    local += f" {actor}. {citation(shared)}"
            return "tenant_link_rule", local

    if re.search(r"\blinux\b", question, re.I) and re.search(r"клиент|доступ|root|tls|пользоват", question, re.I):
        source = next((doc for doc in documents if re.search(r"linux", doc["content"], re.I)
                       and re.search(r"настольн\w* клиент|веб-интерфейс", doc["content"], re.I)), None)
        if source:
            return "linux_rule", f"{source['content']} {citation(source)}"

    plans = {match.group().casefold() for match in PLAN.finditer(question)}
    plan = next(iter(plans)).title() if len(plans) == 1 else ""
    if not plans and account and "plan" in account:
        plan = account["plan"]
    if not plan:
        return None

    requested = FILE_SIZE.findall(question)
    upload_question = re.search(r"размер|(?:лимит|ограничени).{0,45}(?:файл|загруз)", question, re.I) or (
        requested and re.search(r"файл|загруз", question, re.I)
    )
    if upload_question and not re.search(r"квот|суммар|свободн\w* мест", question, re.I):
        match = tariff_rule(documents, plan, re.compile(r"размер (?:одного )?файла", re.I),
                            rf"{AMOUNT}\s*(?:МиБ|ГиБ|MiB|GiB)")
        if match:
            limit, source = match
            lead = f"Максимальный размер одного файла на тарифе {plan} — {limit}."
            if len(requested) == 1 and re.search(r"можно|разреш|пройд|помест|загруз", question, re.I):
                amount = mib(*requested[0])
                limit_amount = mib(*FILE_SIZE.fullmatch(limit).groups())
                if amount < limit_amount or (amount == limit_amount and "граница включается" in source["content"].casefold()):
                    lead += " По ограничению размера такой файл можно загрузить."
                elif amount > limit_amount:
                    lead += " Такой файл превышает лимит и не загрузится."
            return "file_size_rule", f"{lead} {citation(source)}"

    if re.search(r"корзин|срок.*(?:удал|восстанов)|удал[её]н.*(?:дней|дня).*назад", question, re.I):
        match = tariff_rule(documents, plan, re.compile(r"корзин.*(?:хран|дн)|хран.*корзин", re.I),
                            r"\d+\s*(?:дней|дня|день|суток)")
        if match:
            limit, source = match
            lead = f"Срок хранения в корзине на тарифе {plan} — {limit}."
            ages = AGE.findall(question)
            if len(ages) == 1 and re.search(r"назад", question, re.I):
                age, days = int(ages[0]), int(limit.split()[0])
                if age < days:
                    lead += " Срок ещё не истёк."
                elif age > days:
                    lead += " Срок уже истёк."
                if age <= days and re.search(r"ручн.*очист", source["content"], re.I):
                    lead += " Ручная очистка могла удалить файл раньше."
            return "retention_rule", f"{lead} {citation(source)}"

    if re.search(r"истори\w* файл|верси\w* (?:одного )?файл", question, re.I):
        match = tariff_rule(documents, plan, re.compile(r"количество .*верси", re.I), r"\d+")
        if match:
            count, source = match
            if re.search(r"количество.*\bне срок\b", source["content"], re.I):
                return "version_rule", f"На тарифе {plan} хранится до {count} последних версий файла. Это количество версий. {citation(source)}"

    retry = re.search(r"\bRetry-After\s*:\s*(\d+)\b", question, re.I)
    if retry:
        match = tariff_rule(documents, plan, re.compile(r"лимит запросов.*retry-after", re.I),
                            r"\d+\s*(?:запросов\s*)?в минуту")
        if match:
            limit, source = match
            count = limit.split()[0]
            return ("api_rate_rule", f"Повтори запрос не раньше чем через {retry.group(1)} с, "
                    f"как указано в Retry-After. Лимит на тарифе {plan} — {count} запросов в минуту. {citation(source)}")

    if re.search(r"\bsaml\b|\bsso\b", question, re.I):
        for source in documents:
            match = re.search(r"\bSAML SSO доступен только на (?:тарифе\s+)?(\w+)", source["content"], re.I)
            if match:
                allowed = match.group(1)
                availability = "доступен" if allowed.casefold() == plan.casefold() else "недоступен"
                return ("sso_rule", f"На тарифе {plan} SAML SSO {availability}. "
                        f"SAML SSO доступен только на тарифе {allowed}. {citation(source)}")
    return None


class CitationFilter:
    def __init__(self, documents):
        self.sources = {row["document_id"].casefold(): row for row in documents}
        self.pending = ""
        self.accepted = 0
        self.rejected = 0

    def feed(self, text):
        text = self.pending + text
        self.pending = ""
        parts = []
        while "[" in text:
            prefix, _, remainder = text.partition("[")
            parts.append(prefix)
            if "]" not in remainder:
                self.pending = "[" + remainder
                return "".join(parts)
            label, _, text = remainder.partition("]")
            match = CITATION.fullmatch(label.strip())
            source = self.sources.get(match.group(1).casefold()) if match else None
            if source and (match.group(2) is None or int(match.group(2)) == source["version"]):
                parts.append(citation(source))
                self.accepted += 1
            else:
                self.rejected += 1
        parts.append(text)
        return "".join(parts)
