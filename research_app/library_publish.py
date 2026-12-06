"""GitHub Actions entrypoint: validate the staged candidate and publish main."""
import argparse
import os

from research_app.library_sync import github_library, promote


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    token = os.environ.get("GH_TOKEN")
    if not token:
        parser.error("GitHub Actions token is required")
    print("Published:", promote(github_library(args.checkout, args.repository, token), args.candidate))


if __name__ == "__main__":
    main()
