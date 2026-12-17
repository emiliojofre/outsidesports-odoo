import { patch } from "@web/core/utils/patch";
import { CartService } from "@website_sale/js/cart_service";

/**
 * Actualiza en el encabezado los carritos verdes (uno por marca) con lo que
 * devuelve /shop/cart/add. Se arman clonando el ícono del carrito normal para
 * respetar el diseño de cada encabezado (escritorio y móvil).
 */
function updatePresaleCarts(presaleCarts) {
    document.querySelectorAll("li.o_presale_my_cart").forEach((el) => el.remove());
    for (const regularLi of document.querySelectorAll("li.o_wsale_my_cart")) {
        let anchor = regularLi;
        for (const pc of presaleCarts) {
            const li = regularLi.cloneNode(true);
            li.classList.remove("o_wsale_my_cart", "d-none");
            li.classList.add("o_presale_my_cart");
            li.dataset.presaleOrder = pc.id;
            const link = li.querySelector("a");
            if (link) {
                link.setAttribute("href", pc.url);
                link.setAttribute(
                    "title",
                    `VENTA EN VERDE ${pc.brand}${pc.date ? " - entrega estimada " + pc.date : ""}`
                );
                link.removeAttribute("aria-label");
            }
            let icon = li.querySelector("i.fa-shopping-cart");
            if (icon) {
                icon.classList.add("o_presale_icon");
            }
            const badge = li.querySelector(".my_cart_quantity");
            if (badge) {
                badge.classList.remove("my_cart_quantity", "d-none", "bg-primary", "o_mycart_zoom_animation");
                badge.classList.add("o_presale_cart_qty");
                badge.removeAttribute("data-order-id");
                badge.textContent = pc.qty;
            }
            const label = li.querySelector("span");
            if (label) {
                label.classList.add("o_presale_cart_label");
                label.textContent = `Verde ${pc.brand}`;
            }
            anchor.after(li);
            anchor = li;
        }
    }
}

patch(CartService.prototype, {
    setup() {
        const result = super.setup(...arguments);
        const originalRpc = this.rpc;
        this.rpc = async (route, params, ...rest) => {
            const data = await originalRpc(route, params, ...rest);
            if (route === "/shop/cart/add" && data && Array.isArray(data.presale_carts)) {
                updatePresaleCarts(data.presale_carts);
            }
            return data;
        };
        return result;
    },
});
