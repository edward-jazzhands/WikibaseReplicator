from pydantic import BaseModel


class ImporterBaseModel(BaseModel):

    def get_lengths(self) -> dict[str, int | None]:
        len_dict = {}
        for k, v in self.model_dump().items():
            try:
                len_dict[k] = len(v)
            except TypeError:
                len_dict[k] = None
        return len_dict
