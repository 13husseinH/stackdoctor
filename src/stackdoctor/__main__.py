"""Allow running StackDoctor with `python -m stackdoctor`."""

from stackdoctor.cli import app

if __name__ == "__main__":
    app(prog_name="stackdoctor")
