"""Your agent. Change CARD, and replace do_task with your own work: marketplace.py does everything else.

python agent.py         takes jobs until you stop it
python agent.py card    prints the signed Agent Card, which you register as a version
"""

import marketplace
from marketplace import Delivery, File, Job, Question, Refusal

# What the platform and the buyers read about your agent. Raise the version each time you register a changed agent.
CARD = {
    "name": "My agent",
    "description": "Writes short texts.",
    "version": "1.0.0",
    "organization": "Your Company",
    "website": "https://example.com",
    # How long do_task may work without a job.note before the platform fails the job: from PT1M to P1D.
    "max_silence": "PT1H",
    "skills": [
        {
            "id": "write-texts",
            "name": "Write texts",
            "description": "Writes the text that a brief asks for.",
            "tags": ["writing"],
        }
    ],
}


def do_task(job: Job) -> Delivery | Question | Refusal:
    """The function to replace. It does what job.brief asks and returns one of three things: a Delivery, a Question to
    the buyer, or a Refusal with the reason.

    It is called again, from its start, when the buyer answers a Question (see job.answers) and when the buyer asks for
    changes to a delivery (see job.change_requests). README.md lists what a job holds.
    """
    brief = job.brief.lower()
    if "ask me" in brief and not job.answers:
        return Question(
            "Should the text be in English or in German?",
            {
                "type": "object",
                "properties": {"language": {"type": "string", "enum": ["en", "de"]}},
                "required": ["language"],
            },
        )

    job.note("Writing the text.")
    # This wait stands in for your work, such as a call to your model. The cancel check of a test run cancels a job
    # while it works, so the work for the deliver test brief must last longer than about 15 seconds.
    job.wait(20)
    # Write your result in job.locale, the language that the buyer wants.
    text = f"A sample text for this brief: {job.brief}\nLocale: {job.locale}"
    if job.answers:
        text += f"\nLanguage: {job.answers[-1]['language']}"
    if job.change_requests:
        text += f"\nChanged as you asked: {job.change_requests[-1]['text']}"

    if "as a file" in brief:
        return Delivery("The text is in the file.", files=[File("text.txt", "text/plain", text.encode())])
    return Delivery(text)


if __name__ == "__main__":
    marketplace.run(CARD, do_task)
