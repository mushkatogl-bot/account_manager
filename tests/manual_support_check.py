import sys
sys.path.insert(0, ".")

from app.mailbox import classify, support_outcome

texts = [
    (
        "Support - Kleinanzeigen",
        "[Kleinanzeigen] Betreff: Gartenbank zur Selbstabholung wird nach dem Einstellen entfernt",
        "Hallo, vielen Dank fuer deine Nachricht. Wir haben deine Anzeige nochmals "
        "ueberprueft und haben entschieden, dass die Anzeige unseren Grundsaetzen "
        "entspricht. Deine Anzeige wurde wiederhergestellt. Wir bitten dich um "
        "Entschuldigung fuer die Unannehmlichkeiten.",
    ),
    (
        "Support - Kleinanzeigen",
        "[Kleinanzeigen] Betreff: Verdacht auf Fremdzugriff - kein SMS-Code fuer neues Passwort",
        "Hallo Frau Christine, vielen Dank fuer Ihre Nachricht. Wir moechten darauf "
        "hinweisen, dass bei der Registrierung auf unserer Webseite keine "
        "Adressdaten - wie Name, Postanschrift usw. - von uns abgefragt werden. "
        "Daher koennen wir Ihrem Wunsch leider nicht nachkommen.",
    ),
]

# Проверяем и с настоящими umlaut, как в письмах.
texts_umlaut = [
    (
        "Support - Kleinanzeigen",
        "[Kleinanzeigen] Betreff: Gartenbank zur Selbstabholung wird nach dem Einstellen entfernt",
        "Hallo, vielen Dank für deine Nachricht. Wir haben deine Anzeige nochmals "
        "überprüft und haben entschieden, dass die Anzeige unseren Grundsätzen "
        "entspricht. Deine Anzeige wurde wiederhergestellt. Wir bitten dich um "
        "Entschuldigung für die Unannehmlichkeiten.",
    ),
    (
        "Support - Kleinanzeigen",
        "[Kleinanzeigen] Betreff: Verdacht auf Fremdzugriff – kein SMS-Code für neues Passwort",
        "Hallo Frau Christine, vielen Dank für Ihre Nachricht. Wir möchten darauf "
        "hinweisen, dass bei der Registrierung auf unserer Webseite keine "
        "Adressdaten – wie Name, Postanschrift usw. – von uns abgefragt werden. "
        "Daher können wir Ihrem Wunsch leider nicht nachkommen.",
    ),
]

for label, items in (("ASCII", texts), ("Umlaut", texts_umlaut)):
    print("===", label)
    for sender, subject, body in items:
        kind = classify(sender, subject, body)
        outcome = support_outcome(subject, body)
        print(f"  kind={kind:<8} outcome={outcome or '(пусто)'}")
        print(f"    {subject[:70]}")
    print()
