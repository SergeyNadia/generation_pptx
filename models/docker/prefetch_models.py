"""Скачивание локальных моделей fastembed при сборке образа llm.

В контейнере стоит HF_HUB_OFFLINE=1: модели берутся только из кэша образа, сеть при старте
не нужна и версия модели не меняется сама. Скрипт печатает форму пробного вектора —
по ней видно, совпадает ли размерность с DENSE_DIM и COLBERT_DIM.
"""

import argparse

from fastembed import LateInteractionTextEmbedding, TextEmbedding


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", required=True)
    parser.add_argument("--colbert", default="")
    parser.add_argument("--dense", default="")
    args = parser.parse_args()
    if args.colbert:
        colbert = LateInteractionTextEmbedding(args.colbert, cache_dir=args.cache)
        matrix = next(iter(colbert.query_embed("проверка")))
        print(f"ColBERT {args.colbert}: токен-вектор {matrix.shape[-1]}")
    if args.dense:
        dense = TextEmbedding(args.dense, cache_dir=args.cache)
        vector = next(iter(dense.embed(["passage: проверка"])))
        print(f"dense {args.dense}: размерность {len(vector)}")


if __name__ == "__main__":
    main()
