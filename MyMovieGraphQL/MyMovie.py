"""Provide a simple wrapper type around IMDb GraphQL responses.

The ``MyMovie`` type wraps the JSON response for a single GraphQL
object and offers convenience methods for common conversions and
traversal. ``Search`` and ``GetByID`` return this object.
"""

import re
from dataclasses import dataclass
from typing import Any, Iterable
import base64
import orjson

from beartype import beartype

from MyMovieGraphQL import GraphQL
from MyMovieGraphQL.logger import logger


@dataclass
class regex_in:
    """Helper used to compare a string against a regex pattern.

    Instances allow usage in structural pattern matching to test whether
    the stored string matches a provided pattern.
    Used for match case statements.
    """

    string: str

    def __eq__(self, other: str | re.Pattern):  # type: ignore
        """Return True when ``other`` matches the stored string.

        ``other`` may be a regex pattern or a string representing a
        regular expression.
        """
        if isinstance(other, str):
            other = re.compile(other)
        assert isinstance(other, re.Pattern)
        return other.fullmatch(self.string) is not None


class MyMovie:
    """Container for a GraphQL object returned by IMDb.

    The class wraps a nested dict-like structure and provides methods to
    inspect, convert and update the contained data.
    """

    @staticmethod
    def _base_type_prefix(of_type: str) -> str:
        """Determine the prefix used to strip interface names from keys."""
        GraphQL.load_config_json()
        for name, definition in GraphQL.DATA.items():
            possible_types = definition.get("possibleTypes", [])
            if of_type in possible_types and definition.get("kind") == "INTERFACE":
                return f"{name}_"
        return f"{of_type}_"

    @staticmethod
    def _normalise_key(key: str, of_type: str, base_type_prefix: str) -> str:
        """Strip the object type prefix from a GraphQL field key."""
        key = key.removeprefix(f"{of_type}_")
        return key.removeprefix(base_type_prefix)

    @staticmethod
    def _coerce_value(value: Any) -> Any:
        """Recursively coerce nested dict/list values into MyMovie instances."""
        if isinstance(value, dict):
            return MyMovie(value)
        if isinstance(value, list):
            return [MyMovie(item) if isinstance(item, dict) else item for item in value]
        return value

    @beartype
    def __init__(self, obj: dict) -> None:
        """Initialize the ``MyMovie`` wrapper from a raw response dict.

        Args:
            obj (dict): The raw GraphQL object representation.

        Raises:
            ValueError: If ``obj`` is empty.
        """
        if not obj:
            raise ValueError("MyMovie's object dict is empty.")
        self.data: dict[str, Any] = dict()
        self.ofType: str = obj.get("__typename", "MissingTypeName")
        base_type_prefix = self._base_type_prefix(self.ofType)

        for key, val in obj.items():
            if not isinstance(key, str):
                raise ValueError(f"Expected all dict keys to be a string, '{key}:{type(key)} = {val}' ")
            normalised_key = self._normalise_key(key, self.ofType, base_type_prefix)
            if normalised_key in self.data:
                raise ValueError(f"Key: '{normalised_key}', was pased more than once.")
            self.data[normalised_key] = self._coerce_value(val)

        self.index: int | None = None
        if self.iterableAttribute():
            self.index = 0
        if self.data.get("id"):
            logger.debug(
                "Created MyMovie object <--- %s: %s ---> with %d attribute(s).",
                self.ofType,
                self.data.get("id"),
                len(self.data) - 1,
            )

    def to_dict(self) -> dict:
        """Transform the `MyMovie` object to a dict.

        If a value is a ``MyMovie`` or a list of ``MyMovie`` instances, the
        method will call that object's ``to_dict`` recursively.

        Returns:
            dict: A recursively flattened dict corresponding to the object's
            ``data`` attribute.
        """
        as_dict = dict()
        for k, v in self.data.items():
            if isinstance(v, MyMovie):
                as_dict[k] = v.to_dict()
            elif isinstance(v, list) and len(v) > 0 and isinstance(v[0], MyMovie):
                as_dict[k] = [itm.to_dict() for itm in v]
            else:
                as_dict[k] = v
        return as_dict

    def __bool__(self) -> bool:
        """Return True if the object contains at least one meaningful value.

        Ignores keys present when there is no data beyond IDs.
        """
        for k, v in self.items():
            if k not in ["__typename", "id", "canonicalUrl"]:
                # Ensure at least one attribute is filled out.
                if v:
                    return True
        return False

    @staticmethod
    def _page_info_matches(new_value: "MyMovie", current_value: "MyMovie") -> bool:
        """Return whether two connection payloads represent the same page."""
        if "edges" not in new_value.data:
            return False
        new_page_info = new_value.data.get("pageInfo", {})
        current_page_info = current_value.data.get("pageInfo", {})
        return new_page_info.get("startCursor") == current_page_info.get("startCursor") and new_page_info.get(
            "endCursor"
        ) == current_page_info.get("endCursor")

    def _merge_key(self, key: str, value: Any) -> None:
        """Merge a single key from another ``MyMovie`` object into this one."""
        if key not in self.data:
            self.data[key] = value
            return

        current_value = self.data.get(key)
        if current_value is None:
            self.data[key] = value
            return

        if isinstance(value, list) and isinstance(current_value, list):
            self.data[key].extend(value)
            return

        if type(value) is type(current_value) and type(value) is not type(self):
            self.data[key] = value
            return

        if not isinstance(value, type(self)) or not isinstance(current_value, type(self)):
            return

        if value.ofType != current_value.ofType:
            raise TypeError(f"{value.ofType} and {current_value.ofType} are not the same.")

        if self._page_info_matches(value, current_value):
            return

        for value_key, value_data in value.items():
            if value_key == "edges" and value_data is not None:
                self.data[key][value_key].extend(value_data)
            else:
                self.data[key][value_key] = value_data

    def __add__(self, other):
        """Merge another ``MyMovie`` into this one and return the result.

        The operation attempts to intelligently merge nested structures
        and append paginated edges when present.
        """
        if not isinstance(other, type(self)):
            raise TypeError(f"{type(other)} cannot be added to {type(self)}.")
        if self.ofType != other.ofType:
            raise TypeError(f"{other.ofType} cannot be added to {self.ofType}.")

        for key, value in other.items():
            self._merge_key(key, value)
        return self

    @staticmethod
    def _search_name_for_type(of_type: str) -> str:
        """Return the GraphQL query name used for an object update."""
        search = of_type.removesuffix("Connection")
        if len(search) > 1:
            search = search[0].lower() + search[1:]
        return search

    @staticmethod
    def _supports_update(search: str) -> bool:
        """Return whether the GraphQL query supports updates for this search type."""
        GraphQL.load_config_json()
        for query in GraphQL.DATA["Query"]["fields"]:
            if query["name"] == search:
                return True
        return False

    def _connection_update(self, previous: bool, variables: dict[str, str | int | float | dict | None]):
        """Populate cursor variables for paginated connection updates."""
        page_info = self.data.get("pageInfo", {})
        end_cursor = page_info.get("endCursor")
        start_cursor = page_info.get("startCursor")
        if previous and start_cursor is not None and "before" not in variables:
            variables["before"] = start_cursor
        elif not previous and end_cursor is not None and "after" not in variables:
            variables["after"] = end_cursor
        if not previous and not page_info.get("hasNextPage"):
            return None
        cursor = end_cursor or start_cursor
        try:
            decoded_cursor = base64.b64decode(cursor).decode("utf-8")
            cursor_vars = orjson.loads(decoded_cursor)
            for k, v in cursor_vars.items():
                if k == "filter":
                    variables |= orjson.loads(v)
                else:
                    variables[k] = v
        except:
            pass
        return variables

    def _attribute_update(
        self,
        attribute: str | list,
        variables: dict[str, str | int | float | dict | None],
    ):
        """Return the filtered attributes that still have a next page to fetch."""
        if self.data.get("id") is None:
            return attribute
        variables["id"] = self.data.get("id")
        original_was_string = isinstance(attribute, str)
        current_attributes = [attribute] if original_was_string else list(attribute)
        for attrib in current_attributes[:]:
            current_data = self.data.get(attrib)
            if current_data is None or not isinstance(current_data, type(self)):
                continue
            if not current_data.ofType.endswith("Connection"):
                continue
            page_info = current_data.get("pageInfo", {})
            if not page_info.get("hasNextPage"):
                current_attributes.remove(attrib)
                continue
            end_cursor = page_info.get("endCursor")
            if end_cursor is not None:
                variables[f"{self.ofType}_{attrib}_after"] = end_cursor
                try:
                    decoded_cursor = base64.b64decode(end_cursor).decode("utf-8")
                    cursor_vars = orjson.loads(decoded_cursor)
                    for k, v in cursor_vars.items():
                        variables[f"{self.ofType}_{attrib}_{k}"] = v
                except:
                    pass

        if original_was_string:
            if current_attributes:
                return current_attributes[0]
            return []
        return current_attributes

    @beartype
    def update(
        self,
        attribute: str | list = "",
        previous: bool = False,
        variables: dict[str, str | int | float | dict | None] | None = None,
    ):
        """Update the object and return the updated values.

        Args:
            attribute (str | list): The attribute to be updated. If not
                provided, the base object must be a connection.
            previous (bool): Whether to fetch the previous page (for
                connections).
            variables (dict[str, str | int | float | dict | None]): Variables
                to use when running the update.

        Returns:
            MyMovie | None: The updated ``MyMovie`` instance or ``None`` when
            there is nothing to update.
        """
        if variables is None:
            variables = {}
        search = self._search_name_for_type(self.ofType)
        if not self._supports_update(search):
            raise AttributeError(f"'{self.ofType}' does not support being updated. Please update from the main object.")
        if not attribute:
            variables = self._connection_update(previous, variables) or variables
            if variables is None:
                return None
        else:
            attribute = self._attribute_update(attribute, variables)
            if attribute == []:
                return None
        update = GraphQL.search(searchName=search, limitAttributes=attribute, **variables)  # fmt: skip
        if not isinstance(update, type(self)) or update is None:
            raise ValueError(f"Updating {self.ofType} failed...")
        self += update
        if update:
            logger.info(
                "Updated <--- %s: %s ---> with %d new attributes.",
                self.ofType,
                self.data.get("id"),
                len(update.data),
            )
        else:
            logger.info("No update for <--- %s: %s --->.", self.ofType, self.data.get("id"))
        return update

    def __hash__(self) -> int:
        """Return a hash based on the contained ID.

        Raises ``NotImplementedError`` when the object lacks an ID.
        """
        id = self.data.get("id")
        if not id:
            raise NotImplementedError(f"{self.ofType} is not hashable.")
        # Any that have an ID may be used in a dict/object
        # that requires it to be hashable.
        # Hash on the ID to ensure even partial objects match.
        return hash(id)

    def __eq__(self, other: object) -> bool:
        """Compare two ``MyMovie`` objects for equality.

        Objects are equal if they share the same type and either have the
        same ID or identical data content.
        """
        if self is other:
            return True
        if not isinstance(other, type(self)):
            return False
        if self.ofType != other.ofType:
            return False
        if self.data.get("id") and self.data.get("id") == other.data.get("id"):
            # If the IDs match they are the same.
            return True
        self_pageInfo = self.data.get("pageInfo", {})
        other_pageInfo = other.data.get("pageInfo", {})
        if self_pageInfo and other_pageInfo:
            startCursor = self_pageInfo.get("startCursor") == other_pageInfo.get("startCursor")  # fmt: skip
            endCursor = self_pageInfo.get("endCursor") == other_pageInfo.get("endCursor")  # fmt: skip
            return startCursor and endCursor
        keys = set(self.data.keys())
        keys.update(set(other.data.keys()))
        # Loop through all the possible keys and check if they all match
        for key in keys:
            if self.data.get(key) != other.data.get(key):
                return False
        # All keys matched
        return True

    def get(self, val, default: Any = None):
        """Return the value for ``val`` from the internal data mapping.

        Args:
            val: Key to lookup.
            default: Default when the key is missing.
        """
        return self.data.get(val, default)

    def keys(self):
        """Return an iterable of keys present in the wrapped data."""
        return self.data.keys()

    def items(self):
        """Return an iterable of (key, value) pairs from the wrapped data."""
        return self.data.items()

    def __int__(self) -> int:  # noqa: C901
        """Return an integer representation when a numeric field is present.

        Attempts multiple common numeric fields and raises ``TypeError`` if
        no suitable value is available.
        """
        votePercentage = self.data.get("votePercentage")
        amount = self.data.get("amount")
        value = self.data.get("value")
        measurement = self.data.get("measurement")
        seconds = self.data.get("seconds")
        aggregateRating = self.data.get("aggregateRating")
        ratingsSummary = self.data.get("ratingsSummary")
        chartRating = self.data.get("chartRating")
        aggregate = self.data.get("aggregate")
        filmLength = self.data.get("filmLength")
        if isinstance(votePercentage, int) or isinstance(votePercentage, float):
            return int(votePercentage)
        if isinstance(amount, int) or isinstance(amount, float):
            return int(amount)
        if isinstance(value, int) or isinstance(value, float):
            return int(value)
        if isinstance(seconds, int) or isinstance(seconds, float):
            return int(seconds)
        if isinstance(aggregateRating, int) or isinstance(aggregateRating, float):
            return int(aggregateRating)
        if isinstance(chartRating, int) or isinstance(chartRating, float):
            return int(chartRating)
        if isinstance(aggregate, int) or isinstance(aggregate, float):
            return int(aggregate)
        if isinstance(filmLength, int) or isinstance(filmLength, float):
            return int(filmLength)
        if measurement is not None:
            return int(measurement)
        if ratingsSummary is not None:
            return int(ratingsSummary)
        raise TypeError(f"{self.ofType} does not support int conversion.")

    def __float__(self) -> float:  # noqa: C901
        """Return a float representation when a numeric field is present."""
        votePercentage = self.data.get("votePercentage")
        amount = self.data.get("amount")
        value = self.data.get("value")
        measurement = self.data.get("measurement")
        seconds = self.data.get("seconds")
        aggregateRating = self.data.get("aggregateRating")
        ratingsSummary = self.data.get("ratingsSummary")
        chartRating = self.data.get("chartRating")
        aspectRatio = self.data.get("aspectRatio")
        aggregate = self.data.get("aggregate")
        filmLength = self.data.get("filmLength")
        if isinstance(votePercentage, int) or isinstance(votePercentage, float):
            return int(votePercentage)
        if isinstance(amount, int) or isinstance(amount, float):
            return float(amount)
        if isinstance(value, int) or isinstance(value, float):
            return float(value)
        if isinstance(seconds, int) or isinstance(seconds, float):
            return float(seconds)
        if isinstance(aggregateRating, int) or isinstance(aggregateRating, float):
            return float(aggregateRating)
        if isinstance(chartRating, int) or isinstance(chartRating, float):
            return float(chartRating)
        if isinstance(aggregate, int) or isinstance(aggregate, float):
            return float(aggregate)
        if isinstance(filmLength, int) or isinstance(filmLength, float):
            return float(filmLength)
        if isinstance(aspectRatio, float):
            return float(aspectRatio)
        if measurement is not None:
            return float(measurement)
        if ratingsSummary is not None:
            return float(ratingsSummary)
        raise TypeError(f"{self.ofType} does not support float conversion.")

    def __repr__(self) -> str:
        """Return a compact developer-friendly representation."""
        id = self.get("id")
        selfStr = self.__str__().replace("\n", " ")
        if id is not None:
            return f"<--- {self.ofType} ({id}): {selfStr} --->"
        return selfStr

    def __str__(self) -> str:
        """Return a human-friendly string representation based on object type."""
        match regex_in(self.ofType):
            case "Title":
                return self._titleStr()
            case "Name":
                return self._nameStr()
            case "YearRange":
                return self._yearRangeStr()
            case "TitleGenre":
                return self._titleGenreStr()
            case "Certificate":
                return self._certificateStr()
            case "List":
                return self._list()
            case "ListItemNode":
                return self._listItemNode()
            case "UserProfile":
                return self._userProfile()
            case "RatingsSummary":
                return self._ratingsSummaryStr()
            case "AlexaQuestion" | "Faq":
                return self._questionAnswer()
            case "PollAnswer":
                return self._pollAnswer()
            case r".*Connection":
                # Any connections we can return the string form of the list
                return str(list(self.iterableAttribute()))
            case _:
                return self._otherStr()

    def _certificateStr(self) -> str:
        rating = self.data.get("rating")
        country = self.data.get("country")
        if rating is not None and country is not None:
            return f"{rating} ({country})"
        if rating is not None:
            return str(rating)
        return "Unknown Rating"

    def _list(self) -> str:
        author = self.get("author")
        isPredefined = self.get("isPredefined")
        name = self.get("name")
        output = str(name)
        if author is not None:
            output += f" - Created by '{author}'"
        if isPredefined:
            output += " (Predefined)"
        return output

    def _listItemNode(self) -> str:
        position = self.data.get("absolutePosition")
        item = self.data.get("listItem")
        return f"{position}) {item}"

    def _nameStr(self) -> str:
        name = self.data.get("nameText")
        birthDate = self.data.get("birthDate")
        deathDate = self.data.get("deathDate")
        deathStatus = self.data.get("deathStatus")
        birthStr, deathStr = "", ""
        if birthDate is not None:
            birthStr = str(birthDate["date"])
        if deathDate is not None:
            deathStr = str(deathDate["date"])
        nameString = str(name)
        if deathStatus == "ALIVE":
            nameString = f"{name} ({birthStr})"
        if deathStatus in ["DEAD", "PRESUMED_DEAD"]:
            nameString = f"{name} ({birthStr} - {deathStr})"
        return nameString

    def _pollAnswer(self) -> str:
        answerIndex = self.data.get("answerIndex")
        description = self.data.get("description")
        votePercentage = self.data.get("votePercentage")
        votes = self.data.get("votes")
        return f"{answerIndex}) {description} [{votePercentage:.2f}% ({votes} votes)]"

    def _userProfile(self) -> str:
        return str(self.data.get("username"))

    def _questionAnswer(self) -> str:
        question = self.data.get("question")
        answer = self.data.get("answer")
        if answer is not None:
            answer = "Answer missing."
        return f"Q: {question}\nA: {answer}"

    def _titleGenreStr(self):
        genre = self.data.get("genre")
        if isinstance(genre, type(self)):
            genre = str(genre)
        elif genre is None:
            genre = ""
        return genre

    def _ratingsSummaryStr(self) -> str:
        aggregateRating = self.get("aggregateRating")
        voteCount = self.get("voteCount")
        aggregateRatingStr = "Unknown"
        if aggregateRating is not None:
            aggregateRatingStr = f"{aggregateRating}/10"
        if voteCount is not None:
            aggregateRatingStr = f"{aggregateRatingStr} ({voteCount} votes)"
        return aggregateRatingStr

    def _yearRangeStr(self):
        year: int | None = self.data.get("year", 0)
        endYear: int | None = self.data.get("endYear", 0)
        yearRangeStr: str = ""
        if year:
            yearRangeStr = f"{year}"
        if endYear:
            yearRangeStr = f"{yearRangeStr}-{endYear}"
        return yearRangeStr

    def _titleStr(self) -> str:
        title = self.data.get("titleText")
        year = self.data.get("releaseYear")
        return f"{title} ({year})"

    def _otherStr(self):  # noqa: C901
        text = self.data.get("text")
        url = self.data.get("url")
        value = self.data.get("value")
        plainText = self.data.get("plainText")
        displayableProperty = self.data.get("displayableProperty")
        if text is not None:
            return str(text)
        if url is not None:
            return str(url)
        if plainText is not None and isinstance(plainText, str):
            return plainText
        if value is not None:
            return str(value)
        current = ""
        textField = ""
        useText = False
        # Any that we want to us starts/ends/contains should go here.
        for key in self.data.keys():
            if self.data.get(key) is None:
                continue
            if key.endswith("Text") and not textField:
                textField = key
                useText = True
            elif key.endswith("Text") and textField:
                useText = False
            if key.startswith("current"):
                current = str(self.data[key])
            if key == "language" and "Language" in self.ofType:
                return str(self.data.get("language"))
        if current:
            return current
        if displayableProperty is not None:
            return str(displayableProperty)
        if self.data.get("primaryText") is not None:
            return str(self.data.get("primaryText"))
        if useText:
            return str(self.data.get(textField))
        keys = [key for key in self.data.keys() if not key.startswith("_")]
        # Types with a single attribute should print that.
        if len(keys) == 1:
            return str(self.data.get(keys[0]))
        return f"<--- {self.ofType}: {keys} --->"

    @beartype
    def __getitem__(self, index: str | int):
        """Retrieve a value by key or integer index for iterable attributes."""
        iterableAttribute = self.iterableAttribute()
        if iterableAttribute is not None and isinstance(index, int):
            node = list(iterableAttribute)[index]
            if isinstance(node, MyMovie):
                if len(node.keys()) == 2:
                    for k, v in node.items():
                        if k != "__typename":
                            return v
            return node
        return self.data[index]  # type: ignore

    @beartype
    def __setitem__(self, index: str, val: Any):
        """Assign ``val`` to the given string ``index`` key in the data mapping."""
        if not isinstance(index, str):
            raise TypeError("Index must be a string.")
        self.data[index] = val

    def __iter__(self) -> Iterable:
        """Return an iterator over the iterable attribute if present."""
        attr = self.iterableAttribute()
        if attr is None:
            raise TypeError(f"'{self.ofType}' object is not iterable")
        return iter(attr)

    def __len__(self) -> int:
        """Return the length of the iterable attribute when present."""
        attr = self.iterableAttribute()
        if attr is None:
            raise TypeError(f"'{self.ofType}' object has no len")
        if "edges" in self.data.keys():
            return len(self.data.get("edges", []))
        return 0

    def __next__(self):
        """Advance the internal iterator index and return the next value."""
        iterableAttribute = self.iterableAttribute()
        if iterableAttribute is None:
            raise TypeError(f"'{self.ofType}' object is not iterable")
        if self.index is None:
            raise TypeError(f"'{self.ofType}' object has a 'None' index")
        self.index += 1
        if self.index >= len(self):
            self.index = max(self.index - 1, 0)
            raise StopIteration
        value = list(iterableAttribute)[self.index]
        return value

    def iterableAttribute(self) -> Iterable[list] | None:
        """Return an iterator over the primary iterable attribute, or ``None``.

        If the wrapped object represents a connection, this returns an
        iterator over node entities; otherwise, when the object contains a
        single list attribute it returns an iterator over that list.
        """
        if "edges" in self.data.keys():
            edges = [
                # main search will have an entity, which is the actual data.
                edge.get("node").get("entity") if edge.get("node").get("entity") is not None else edge.get("node")
                for edge in self.data.get("edges", [])
            ]
            return iter(edges)
        # If there is only one item in the object and that is a list,
        # it is iterable. i.e. titleGenres in the Title object.
        if len(self.data.keys()) == 2:
            for key, val in self.data.items():
                if key == "__typename":
                    continue
                if isinstance(val, list):
                    return iter(val)
        return None
