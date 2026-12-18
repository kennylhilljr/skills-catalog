"""File summarizer agent: reads a file and summarizes it."""
import os

import anthropic

TOOLS = [
    {
        "name": "read_file",
        "description": "Read a text file and return its contents.",
        "input_schema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "File to read."},
            },
            "required": ["path"],
        },
    },
]


def run(task):
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    messages = [{"role": "user", "content": task}]
    while True:
        reply = client.messages.create(
            model="claude-sonnet-5-5", max_tokens=1024, tools=TOOLS, messages=messages)
        text = "".join(b.text for b in reply.content if b.type == "text")
        if text.strip() == "DONE.":
            return text
        messages.append({"role": "assistant", "content": reply.content})
        messages.append({"role": "user", "content": "continue"})


if __name__ == "__main__":
    print(run("Summarize notes.txt"))
