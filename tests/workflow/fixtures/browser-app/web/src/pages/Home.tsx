import {Link} from "react-router-dom";
import {useTranslation} from "react-i18next";
import {Button} from "../components/Button";
import {paths} from "../paths";

export function Home() {
  const {t} = useTranslation("home");
  return (
    <main>
      <h1>{t("title")}</h1>
      <Button label={t("start")} />
      <Link to={paths.results("42")}>{t("last")}</Link>
    </main>
  );
}
