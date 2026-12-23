import argparse
import os
from pathlib import Path

from agent import SupportAgent
from orders import DEFAULT_DB_PATH, OrderStore


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato customer support CLI")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--model", default=os.getenv("OPENAI_MODEL", "auto"))
    parser.add_argument(
        "--base-url",
        default=os.getenv("GATEWAY_BASE_URL", "http://localhost:8000/v1"),
    )
    args = parser.parse_args()
    try:
        agent = SupportAgent(
            base_url=args.base_url,
            model=args.model,
            orders=OrderStore(args.db),
        )
    except ValueError as error:
        parser.error(str(error))

    print("Tomato Support demo. Type 'exit' to quit.")
    try:
        while True:
            try:
                message = input("\nYou: ").strip()
            except EOFError:
                break
            if message.lower() in {"exit", "quit"}:
                break
            if not message:
                continue
            try:
                reply = agent.reply(message)
            except Exception as error:
                print(f"Agent error: {error}")
                continue
            print(f"\nSupport: {reply.message}")
            if reply.tool_events:
                print("Tools: " + ", ".join(event["name"] for event in reply.tool_events))
            if reply.trace_ids:
                print("Gateway traces: " + ", ".join(reply.trace_ids))
            for turn in reply.turns:
                if turn["tool_calls"]:
                    print(
                        f"Tool-call trace {turn['request_id']}: "
                        + ", ".join(turn["tool_calls"])
                    )
    finally:
        agent.close()


if __name__ == "__main__":
    main()
