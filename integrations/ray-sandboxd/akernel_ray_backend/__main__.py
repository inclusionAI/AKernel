"""Keep the Ray actor and tasks in an importable module for cloudpickle."""

from .reaper import main

if __name__ == "__main__":
    main()
