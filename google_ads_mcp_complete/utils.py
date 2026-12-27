from datetime import date, datetime


def resource_id(resource_name: str) -> str:
    """Return the object's own ID: "customers/1/adGroupAds/2~3" gives "3"."""
    return resource_name.split("/")[-1].split("~")[-1]


def micros_to_currency(micros: int) -> float:
    """Convert micros to currency amount.

    Args:
        micros: Amount in micros (1,000,000 micros = 1 currency unit)

    Returns:
        Currency amount as float
    """
    return micros / 1_000_000


def parse_date(date_str: str) -> date:
    """Parse date string in various formats.

    Args:
        date_str: Date string in format YYYY-MM-DD, YYYYMMDD, or MM/DD/YYYY

    Returns:
        date object
    """
    # Remove any whitespace
    date_str = date_str.strip()

    # Try different formats
    formats = [
        "%Y-%m-%d",  # 2024-01-15
        "%Y%m%d",    # 20240115
        "%m/%d/%Y",  # 01/15/2024
        "%d/%m/%Y",  # 15/01/2024
        "%Y/%m/%d",  # 2024/01/15
    ]

    for fmt in formats:
        try:
            return datetime.strptime(date_str, fmt).date()
        except ValueError:
            continue

    raise ValueError(f"Unable to parse date: {date_str}")
