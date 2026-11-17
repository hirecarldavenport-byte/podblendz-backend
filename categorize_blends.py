"""
One-time script: files the blends that are still "Uncategorized" under a board.

Run it from the project root (next to the podpal folder):

    python categorize_blends.py            # preview only, changes nothing
    python categorize_blends.py --apply    # saves the changes

It only touches blends whose board is empty or "Uncategorized".
Edit BOARD_FOR below if you disagree with a choice.
"""

import sys

from podpal.db.session import SessionLocal
from podpal.db.models import Blend

# blend id -> board
BOARD_FOR = {
    "2c37437f-e13d-421f-a952-b14786830cb2": "Business",       # What habits create extraordinary careers over decades?
    "6d645d22-67ff-4d55-95a0-2a1cc71ba2c4": "Parenting",      # What skills will matter most for children graduating in 2040?
    "3fa97e59-85a6-4b3e-bce2-4b4498fb1d76": "World Affairs",  # What are the best places to live?   (judgment call)
    "ec04c30a-0096-4136-86af-14184fb3cacb": "Relationships",  # When Helping Too Much Becomes a Problem.
    "3074f104-3ed3-4193-bac8-083dbcd24c6e": "Relationships",  # When Helping Too Much Becomes a Problem.
    "cee74b54-6ac1-4581-a436-0607dee467a1": "Business",       # The Myth of 'If You Want It Done Right, Do It Yourself.
    "4fa609bc-c6aa-40bd-82ff-4904175e4f31": "Politics",       # Were mandatory COVID vaccines illegal?
    "bcf17920-e854-4d42-b900-9ae8db3f422f": "Brain Health",   # What are the health benefits of marijuana?
    "0465b31c-b799-4f25-9fd3-8b44c36b7a02": "Media",          # What are the benefits of reading books?
    "5b50b9b6-470b-42e2-b6a3-d35cb0c24afe": "Brain Health",   # How do people overcome adversity and become stronger?
    "a45beefe-0194-4178-b24c-f1b60f15d25c": "Brain Health",   # How do people build resilience after loss?
    "7d8e8578-f785-468b-82d4-e994a1cb8e43": "Brain Health",   # Parkinson's and Exercise
}

UNSET = {None, "", "Uncategorized"}


def main(apply: bool) -> None:
    db = SessionLocal()
    try:
        changed = 0
        for blend in db.query(Blend).all():
            if blend.board not in UNSET:
                continue

            new_board = BOARD_FOR.get(str(blend.id))
            if not new_board:
                print(f"  no board chosen yet : {blend.id}  {blend.title}")
                continue

            print(f"  {blend.board or '(empty)':<14} -> {new_board:<14} {blend.title}")
            if apply:
                setattr(blend, "board", new_board)
            changed += 1

        if apply:
            db.commit()
            print(f"\nSaved {changed} change(s).")
        else:
            print(f"\nPreview only: {changed} blend(s) would change. "
                  f"Run with --apply to save.")
    finally:
        db.close()


if __name__ == "__main__":
    main("--apply" in sys.argv)
