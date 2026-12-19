import {useTranslation} from "react-i18next";
import {Chart} from "../components/Chart";

export function Component() {
  const {t} = useTranslation("results");
  const ratio = 3 / 4;
  return <section title={t("title")}><Chart ratio={ratio} /></section>;
}
